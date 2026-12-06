# Kubernetes example

One Gameroom server pod, one persistent volume, and one HTTPS hostname serve the
player, control API, media WebSockets, and optional Discord integration. The
examples use stable Kubernetes APIs and Kustomize. Nothing is applied by the
server build or by its tests.

```text
HTTPS / WSS clients → your Ingress controller → ClusterIP Service → server pod
                                                                  ├─ WASM + fanout
                                                                  ├─ saved device data on PVC
                                                                  └─ Discord module (optional)
```

## Configure and build

1. Replace `your-dockerhub-username/gameroom:replace-me` in
   `base/deployment.yaml` with your Docker Hub username and released tag or
   digest. Kubernetes does not expand environment variables in image fields. The
   [tag-triggered workflow](../../.github/workflows/release-server.yml)
   publishes `<DOCKERHUB_USERNAME>/gameroom:X.Y.Z` to Docker Hub, with moving
   `X`, `X.Y`, and `latest` aliases; its Actions summary
   also records the immutable image digest. Use that image or digest directly.
   For a manual build instead, run from the `gameroom-server` directory.
   Set `DOCKERHUB_USERNAME` in your shell to your Docker Hub username first:

   ```sh
   docker build --target runtime -t "${DOCKERHUB_USERNAME}/gameroom:YOUR_TAG" .
   docker push "${DOCKERHUB_USERNAME}/gameroom:YOUR_TAG"
   ```

2. Replace `gameroom.example.com` in `base/ingress.yaml` and the `PUBLIC_URL`
   literal in `base/kustomization.yaml`. Select your installed controller's
   `ingressClassName` and point that hostname at it. If your registry is private,
   configure its image-pull secret on the pod/service account.

3. Use your cluster's default StorageClass or set one in `base/pvc.yaml`.
   The example requests 1 GiB for device identities, saved settings, and service
   credentials; it does not record stream media to the volume.

4. Create the namespace and secrets. These commands are examples for you to run
   against your own cluster. Keep generated credentials outside version control:

   ```sh
   kubectl create namespace gameroom
   umask 077
   printf 'ADMIN_TOKEN=%s\n' "$(openssl rand -hex 32)" > server-secrets.env
   kubectl -n gameroom create secret generic gameroom-server-secrets \
     --from-env-file=server-secrets.env
   kubectl -n gameroom create secret tls gameroom-tls \
     --cert=fullchain.pem --key=privkey.pem
   ```

   `server-secret.example.yaml` shows the equivalent Secret shape; it is not
   included in the kustomization. `BOT_CONTROL_TOKEN` is optional and is for an
   external bot/API consumer. The embedded Discord module calls the server's
   control service directly. You can have your existing certificate automation
   manage `gameroom-tls` instead of creating it manually.

## Convert existing environment files

`env-to-secrets.sh` writes the server Secret and, when an application ID and
public key are supplied, the Discord Secret. It requires Bash and awk.
From the server repository root:

```sh
./deploy/kubernetes/env-to-secrets.sh \
  --output deploy/kubernetes/secrets.yaml \
  .env discord/.env data/control/bootstrap.env
```

Pass the files that exist in your installation. Later files override earlier
ones; placing `bootstrap.env` last preserves the server's generated tokens.
`ADMIN_TOKEN` is required. `BOT_CONTROL_TOKEN` is optional and is generated
when omitted. Presenter enrollment tokens are generated after signing into
`https://<server>/admin` with the admin token; they are not environment settings.
The Discord
application ID and public key must either both be present or both be absent.
Other variables, including `DISCORD_BOT_TOKEN`, are omitted.
Stream passwords are set by relay owners in the presenter. They are not server
environment settings and are not part of this Secret.
Set `DISCORD_GUILD_IDS` in the `gameroom-discord` Secret to a comma-separated
list of Discord server IDs. Members of those servers can enroll through
`/stream`. For a single-server setup, the server falls back to the legacy
`DISCORD_GUILD_ID` when the list is empty. The converter writes the effective
setting. `PUBLIC_URL` must be the server's public HTTPS origin.

The output uses namespace `gameroom`; `--namespace NAME` overrides it. The
converter accepts single-line assignments, optional `export`, comments, CRLF,
and single/double quotes. Double quotes support `\\`, `\"`, `\n`, `\r`, and `\t`.
Values are literal: variable interpolation, command substitution, and shell
execution are not performed. Multiline assignments are not supported.

The file is written atomically with mode 0600. It is not printed or applied.
`secrets.yaml` is ignored by Git and is not included in the kustomizations.
After creating the namespace, apply it explicitly:

```sh
kubectl apply -f deploy/kubernetes/secrets.yaml
```

Set `PUBLIC_URL` and `DISCORD_ENABLED` in the manifests separately. Secrets do
not include the device database: copy the existing `control/` directory to the
PVC to retain enrolled devices, saved settings, and Discord ownership links.
Sunshine pairing remains on the presenter machine.

Converter checks use fake credentials in the server test suite:

```sh
docker compose --profile test run --build --no-deps --rm tests \
  python -m unittest tests.test_env_to_secrets -v
```

## Render and deploy

From this directory:

```sh
kubectl kustomize base
kubectl apply -k base
kubectl -n gameroom rollout status deployment/gameroom
```

The pod listens on plain HTTP port 18443 with `TLS_ENABLED=false`; the Ingress
provides the public TLS certificate. Native clients still use an `https://` URL
and WSS, and Discord still calls HTTPS. The controller must forward WebSocket
upgrades and preserve paths without rewriting. Configure long-lived WebSocket
timeouts and HTTP-to-HTTPS redirects in your chosen controller; these settings
are controller-specific and are deliberately not tied to one controller here.
The `/` Prefix route also covers `/control`, `/ingest/...`, `/watch/...`, and
`/discord/interactions` when enabled.

Password attempt limits use the direct peer address by default. If your ingress
sets or appends `X-Forwarded-For`, set `TRUSTED_PROXY_NETWORKS` in the ConfigMap
to the CIDRs of the trusted proxy peers. The server walks the header from the
proxy toward the client and stops at the first untrusted address.

Startup, readiness, and liveness probes call the pod's HTTP `/health` endpoint.
The process runs as UID/GID 10001, with a read-only root filesystem, a writable
PVC at `/app/data`, and a disk-backed temporary volume at `/app/build/tmp`.
The volume driver must honor `fsGroup` or otherwise provision writable storage
for that UID/GID. Resource requests/limits are starting values to tune from
your actual streams and viewers.

Both kustomizations have been rendered locally and checked with kubeconform
0.8.0 in strict mode against Kubernetes 1.36.0 schemas, including both example
Secret shapes. This validates the resource definitions; the hostname, image,
Ingress controller, certificates, and storage must still be supplied for your
cluster. No cluster deployment was performed during that check.

Keep **one replica** and the **Recreate** strategy. Rooms, native-client control
sockets, and fanout are held in one process. A restart ends active rooms and
viewing links; enrolled devices and Discord ownership links persist on the PVC.
Additional replicas need shared routing/state and are not supported by this
example. Kustomize hashes the ConfigMap name so configuration changes roll the
pod rather than silently leaving the old environment running.

To retain an existing installation, copy its `control/` data into the new PVC
while both installations are stopped, and preserve its setup/service tokens.
The old localhost development TLS certificate is not the public Ingress
certificate. A fresh data volume instead starts a new server identity/database
and requires enrolling clients with that server.

## Enable Discord in the same pod

The same `<DOCKERHUB_USERNAME>/gameroom:X.Y.Z` image supports both modes. Keep the image
configured in `base/deployment.yaml`; the Discord overlay does not replace it.
Create the `gameroom-discord` Secret with `DISCORD_APPLICATION_ID` and
`DISCORD_PUBLIC_KEY`; `discord-secret.example.yaml` shows its shape. These values
configure request verification. The Discord bot token is only needed by the
separate, explicit command-registration step and is not mounted into this pod.

```sh
kubectl kustomize overlays/discord
kubectl apply -k overlays/discord
```

The overlay sets `DISCORD_ENABLED=true` and loads the integration inside the
same server process. Set the application's Discord interaction endpoint to
`https://YOUR_HOST/discord/interactions`. From the repository root on your
workstation, run `./discord/register SERVER_ID` for each installed Discord
server. The script sends the request directly to Discord. The bot posts watch
links in the channel where the request was made.
See [command registration](../../discord/README.md#register-discord-commands).

The base sets `DISCORD_ENABLED=false` and needs no Discord credentials.
To disable it again, apply the base configuration. Both modes use the same
image, persistent device database, and streaming API. Changing the environment
configuration restarts the pod; it does not rebuild or switch the image.

References: [Kustomize](https://kubernetes.io/docs/tasks/manage-kubernetes-objects/kustomization/),
[Ingress and TLS](https://kubernetes.io/docs/concepts/services-networking/ingress/),
[probes](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/),
and [volume/security contexts](https://kubernetes.io/docs/tasks/configure-pod-container/security-context/).
The Kubernetes documentation recommends Gateway API for new routing features;
this simple example uses the stable Ingress API supported by many existing
clusters. Either front end can route to this same Service.
