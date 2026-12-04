"""Manage PR Applications; Argo CD owns all generated workload resources."""
import hashlib
import os
import re
import time

from kubernetes import client, config
from kubernetes.client.rest import ApiException


def application_name(repo, number):
    return f"shadow-{hashlib.sha256(repo.encode()).hexdigest()[:12]}-pr{int(number)}"


def api():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.CustomObjectsApi()


def args(name):
    return dict(group="argoproj.io", version="v1alpha1", plural="applications",
                namespace=os.getenv("ARGOCD_NAMESPACE", "argocd"), name=name)


def application(repo, number, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Argo CD requires the immutable PR head SHA")
    allowed = os.environ.get("SHADOW_ALLOWED_REPOS", "").split(",")
    if repo not in allowed:
        raise ValueError("Repository is not in SHADOW_ALLOWED_REPOS")
    name = application_name(repo, number)
    return {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
        "metadata": {"name": name, "namespace": args(name)["namespace"],
                     "finalizers": ["resources-finalizer.argocd.argoproj.io"]},
        "spec": {
            "project": "shadow-compose",
            "source": {"repoURL": f"https://github.com/{repo}.git",
                       "targetRevision": revision, "path": ".",
                       "plugin": {"name": "compose"}},
            "destination": {"server": "https://kubernetes.default.svc", "namespace": name},
            "syncPolicy": {"automated": {"prune": True, "selfHeal": True},
                           "syncOptions": ["CreateNamespace=true"],
                           "managedNamespaceMetadata": {"labels": {
                               "pod-security.kubernetes.io/enforce": "restricted"}},
                           "retry": {"limit": 5, "backoff": {"duration": "5s", "factor": 2, "maxDuration": "1m"}}},
        },
    }


def sync_shadow(repo, number, revision, service, port):
    body = application(repo, number, revision)
    name = body["metadata"]["name"]
    connection = api()
    try:
        connection.get_namespaced_custom_object(**args(name))
    except ApiException as exc:
        if exc.status != 404:
            raise
        create_args = args(name)
        create_args.pop("name")
        connection.create_namespaced_custom_object(**create_args, body=body)
    else:
        connection.patch_namespaced_custom_object(**args(name), body={"spec": body["spec"]})
    deadline = time.monotonic() + int(os.getenv("ARGOCD_SYNC_TIMEOUT", "300"))
    while time.monotonic() < deadline:
        current = connection.get_namespaced_custom_object(**args(name))
        if current["spec"]["source"]["targetRevision"] != revision:
            raise RuntimeError("Application was superseded by a newer PR event")
        state = current.get("status", {})
        if (state.get("sync", {}).get("revision") == revision
                and state.get("sync", {}).get("status") == "Synced"
                and state.get("health", {}).get("status") == "Healthy"):
            return f"http://{service}.{name}.svc.cluster.local:{port}"
        time.sleep(3)
    raise RuntimeError(f"Argo CD sync timed out for {name}; inspect Application conditions")


def delete_shadow(repo, number):
    try:
        api().delete_namespaced_custom_object(**args(application_name(repo, number)),
                                             body=client.V1DeleteOptions())
    except ApiException as exc:
        if exc.status != 404:
            raise
