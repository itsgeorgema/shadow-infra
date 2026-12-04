# Compose → Argo CD → EKS

This opt-in backend deploys all services from a target repository's root
`docker-compose.yaml`. The watcher creates an Application pinned to the PR head
SHA; the repo-server plugin runs Kompose; Argo CD syncs Deployments and ClusterIP
Services into a repository-specific PR namespace. Automated pruning and self-heal
are enabled. Closing a PR deletes the Application with its cascading finalizer.
Empty namespaces are retained and can be removed after resource deletion completes.

## Install on an existing EKS cluster

1. Select the cluster: `aws eks update-kubeconfig --region REGION --name CLUSTER`.
   Install a supported Argo CD release in `argocd` using its official installation
   instructions. This integration uses an in-cluster destination; run the watcher
   and Argo CD on the same EKS cluster.
2. Build and push the plugin from the repository root:

   ```sh
   docker build -t YOUR_REGISTRY/compose-plugin:1 argocd
   docker push YOUR_REGISTRY/compose-plugin:1
   ```

   Replace the image in `repo-server-patch.yaml`, then apply:

   ```sh
   kubectl -n argocd patch deployment argocd-repo-server --type=strategic --patch-file argocd/repo-server-patch.yaml
   kubectl -n argocd rollout status deployment/argocd-repo-server
   ```

3. Set the exact trusted repository URL in `project.yaml`, then
   `kubectl apply -f argocd/project.yaml`. Register private repository credentials
   with Argo CD separately; the watcher's `GITHUB_TOKEN` is not passed to Argo CD.
   Never commit Git credentials or environment secrets in Compose.
4. Rebuild/push the watcher image and update `k8s/pr-watcher.yaml` to that image.
   Deploy the existing `k8s/` stack with its configured secrets. Enable the backend:

   ```sh
   kubectl -n shadow-infra set env deployment/pr-watcher SHADOW_BACKEND=argocd SHADOW_ALLOWED_REPOS=OWNER/REPO ARGOCD_NAMESPACE=argocd ARGOCD_SYNC_TIMEOUT=300
   ```

   Persist these environment values in your deployment configuration. The default
   `SHADOW_BACKEND=kubernetes` retains direct Deployment management. Switch only
   after closing existing shadows; backend switching does not migrate resources.
5. Build PR images in trusted CI and push them to ECR **before** updating the
   Compose file with immutable image tags/digests. EKS node roles (or Fargate pod
   execution roles) need ECR pull permission and network connectivity. No Docker
   socket, AWS access key, or image-build privilege is used by this integration.
6. Open a same-repository PR and inspect:

   ```sh
   kubectl -n argocd get applications
   kubectl get namespaces
   kubectl -n argocd describe application APPLICATION_NAME
   kubectl -n APPLICATION_NAME get deployments,services,pods
   ```

## Compose contract

The plugin accepts `version`, `name`, and `services`. Each service requires an
explicit prebuilt `image`, a DNS-compatible name, and may specify TCP `ports`,
`expose`, explicit mapping `environment`, `command`, `entrypoint`, `working_dir`,
and `restart`. Published host ports are normalized to container ports. The first
service with `ports` is the HTTP shadow target. Internal service DNS names remain
unchanged because each PR has its own namespace.

Builds, interpolation, volumes, healthchecks, dependencies, custom networks,
Compose secrets/configs, labels, and other fields fail conversion explicitly.
The root Compose file in **this** repository is a local development stack and is
not a valid deployment input without adapting it to this contract. Images must
run as UID 10001 without elevated privileges; generated pods disable service
account token mounting and use restricted security settings. Services must expose
unprivileged ports. Add Kubernetes-native secret/probe/storage support before
using workloads requiring those features.

Example target repository file (use real ECR images):

```yaml
services:
  api:
    image: ACCOUNT.dkr.ecr.REGION.amazonaws.com/api:COMMIT_SHA
    ports: ["8080:8000"]
    environment:
      SHADOW_MODE: "true"
```

## Operational limits

Only allowlisted same-repository PRs are deployed; fork PRs are skipped. The
AppProject limits destinations and resource kinds. Repository writers must be
trusted to deploy code. Namespace isolation is not network isolation; apply your
cluster's quotas and network policies as appropriate.

The watcher waits for the exact revision to be `Synced` and `Healthy` before
marking it active or changing traffic. This can exceed GitHub's delivery timeout;
use a durable webhook queue/retry proxy in production and redeliver failed events.
The current watcher does not provide a persistent event queue or ordering across
replicas. Argo CD continues reconciling after a watcher timeout, but activation
requires a successful retry. One traffic-splitter target is active at a time;
closing another PR does not intentionally clear that target. Concurrent deliveries
should be serialized by the webhook queue. App deletion is asynchronous; inspect
finalizers if cleanup stalls. Sync health uses Kubernetes rollout health; define
application-level readiness support before treating it as a functional check.

If the base stack is also Argo-managed, configure `ignoreDifferences` for the
traffic-splitter's `SHADOW_URL` and `DEPLOYMENT_ID` environment values and enable
`RespectIgnoreDifferences=true`, or reconciliation will revert runtime routing.

## Validation

```sh
python -m pip install -r pr-watcher/requirements.txt
python -m unittest discover -s tests -v
```

References: [Argo CD sidecar plugins](https://argo-cd.readthedocs.io/en/stable/operator-manual/config-management-plugins/),
[automated sync](https://argo-cd.readthedocs.io/en/stable/user-guide/auto_sync/),
[ECR on EKS](https://docs.aws.amazon.com/AmazonECR/latest/userguide/ECR_on_EKS.html).
