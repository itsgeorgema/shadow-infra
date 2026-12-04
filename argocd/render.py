"""Convert a deliberately bounded Compose deployment spec without running repo code."""
import json
import re
import subprocess
import sys
import tempfile

import yaml


def normalize(compose):
    if not isinstance(compose, dict) or not compose.get("services"):
        raise ValueError("Compose must contain services")
    if set(compose) - {"version", "name", "services"}:
        raise ValueError("Top-level volumes/networks/secrets/configs are not supported")
    allowed = {"image", "ports", "expose", "environment", "command", "entrypoint", "working_dir", "restart"}
    for name, service in compose["services"].items():
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
            raise ValueError(f"Service {name} must be a Kubernetes DNS label")
        if set(service) - allowed:
            raise ValueError(f"Unsupported Compose fields for {name}: {sorted(set(service) - allowed)}")
        if not service.get("image"):
            raise ValueError(f"{name} requires a prebuilt registry image")
        if "${" in json.dumps(service):
            raise ValueError("Environment interpolation is not supported; use explicit deployment values")
        env = service.get("environment", {})
        if not isinstance(env, dict) or any(v is None for v in env.values()):
            raise ValueError("environment must be a mapping with explicit values")
        service["environment"] = {k: str(v) for k, v in env.items()}
        # EKS Services expose the container port, never the host's published port.
        ports = []
        for port in service.get("ports", []):
            target = port.get("target") if isinstance(port, dict) else str(port).split(":")[-1]
            protocol = port.get("protocol", "tcp") if isinstance(port, dict) else "tcp"
            if "/" in str(target):
                target, protocol = str(target).split("/")
            if protocol != "tcp" or not str(target).isdigit() or not 1 <= int(target) <= 65535:
                raise ValueError("Only single TCP container ports are supported")
            ports.append(str(target))
        service["ports"] = ports
    return compose


def render():
    with open("docker-compose.yaml") as source:
        compose = normalize(yaml.safe_load(source))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as source:
        yaml.safe_dump(compose, source)
        source.flush()
        result = subprocess.run(["kompose", "convert", "-f", source.name, "--stdout"],
                                check=True, capture_output=True, text=True)
    documents = list(yaml.safe_load_all(result.stdout))
    resources = []
    for document in documents:
        resources.extend(document["items"] if document.get("kind") == "List" else [document])
    if not resources:
        raise ValueError("Conversion produced no resources")
    for resource in resources:
        # Kompose records the random temp filename; omit it to keep GitOps deterministic.
        resource.get("metadata", {}).get("annotations", {}).pop("kompose.cmd", None)
        if resource["kind"] not in {"Deployment", "Service"}:
            raise ValueError(f"Unexpected resource kind: {resource['kind']}")
        if resource["kind"] == "Deployment":
            resource["spec"]["template"].get("metadata", {}).get("annotations", {}).pop("kompose.cmd", None)
            pod = resource["spec"]["template"]["spec"]
            pod["automountServiceAccountToken"] = False
            pod["securityContext"] = {"runAsNonRoot": True, "runAsUser": 10001,
                                      "seccompProfile": {"type": "RuntimeDefault"}}
            for container in pod["containers"]:
                container["securityContext"] = {"allowPrivilegeEscalation": False,
                                                "capabilities": {"drop": ["ALL"]}}
    yaml.safe_dump_all(resources, sys.stdout)


if __name__ == "__main__":
    render()
