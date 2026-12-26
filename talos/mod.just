set shell := ['bash', '-euo', 'pipefail', '-c']

# Talos machine configs are rendered from Jinja templates in this dir. Their secrets
# come from one 1Password document, the `talosctl gen secrets` bundle (see `secrets`).
# talos_version / kubernetes_version below are the single source of truth for image
# tags (Renovate bumps them here; the templates receive them via -D):
#   just template <tmpl> | ... -> talosctl machineconfig patch
# No talhelper, no SOPS. Requires: minijinja-cli, op (signed in), talosctl, yq, jq, curl.

# renovate: datasource=custom.talos-factory depName=siderolabs/talos
talos_version := "v1.15.0"
# renovate: datasource=docker depName=ghcr.io/siderolabs/kubelet
kubernetes_version := "v1.38.0"

[private]
default:
    @just --list talos

# Node role: a node is a worker when nodes/worker/<node>.yaml.j2 exists, otherwise a
# combined control-plane + worker (every kvrnts MS01). The role picks the role patch
# (<role>.yaml.j2), the node file directory and the Image Factory schematic.
[private]
role node:
    @[[ -f "{{ source_directory() }}/nodes/worker/{{ node }}.yaml.j2" ]] && echo worker || echo controlplane

# The Talos secrets bundle (output of `talosctl gen secrets`)
[private]
secrets:
    @op document get talos-secrets --vault k8s

# Node IP as declared in its BondConfig (every node has a bond0, even single-link workers)
[private]
node-ip node:
    #!/usr/bin/env bash
    set -euo pipefail
    role=$(just talos role "{{ node }}")
    minijinja-cli "{{ source_directory() }}/nodes/${role}/{{ node }}.yaml.j2" | yq 'select(.kind == "BondConfig") | .addresses[0].address' | cut -d/ -f1

[doc('Print the Image Factory schematic ID (role: controlplane | worker)')]
schematic-id role='controlplane':
    #!/usr/bin/env bash
    set -euo pipefail
    file=schematic.yaml.j2
    [[ "{{ role }}" == "worker" ]] && file=worker-schematic.yaml.j2
    curl -sX POST --data-binary @<(minijinja-cli "{{ source_directory() }}/${file}") https://factory.talos.dev/schematics | jq -r '.id'

[doc('Download the Talos ISO matching the current schematic (role: controlplane | worker)')]
download-image role='controlplane':
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just talos schematic-id "{{ role }}")
    curl -fL --remove-on-error --progress-bar \
        -o "{{ source_directory() }}/talos-{{ talos_version }}-{{ role }}-${id:0:8}.iso" \
        "https://factory.talos.dev/image/${id}/{{ talos_version }}/metal-amd64.iso"
    just log info "Downloaded ISO" "role" "{{ role }}" "schematic" "${id:0:8}" "version" "{{ talos_version }}"

[doc('Generate talosconfig at the repo root from the 1Password talos secrets')]
talosconfig:
    #!/usr/bin/env bash
    set -euo pipefail
    # Mint a fresh admin talosconfig signed by the existing cluster CA (no cluster
    # access needed).
    secrets=$(just talos secrets)
    talosctl gen config kubernetes https://10.13.17.17:6443 \
        --with-secrets /dev/stdin \
        --output-types talosconfig \
        --output "{{ justfile_directory() }}/talosconfig" --force <<<"$secrets"
    talosctl --talosconfig "{{ justfile_directory() }}/talosconfig" \
        config endpoint 10.13.17.22 10.13.17.23 10.13.17.24
    # Default nodes (all three) so `talosctl` without -n and the reset recipe work
    talosctl --talosconfig "{{ justfile_directory() }}/talosconfig" \
        config node 10.13.17.22 10.13.17.23 10.13.17.24
    just log info "Wrote talosconfig" "path" "{{ justfile_directory() }}/talosconfig"

[doc("Render a node's full machine config to stdout")]
render node:
    #!/usr/bin/env bash
    set -euo pipefail
    role=$(just talos role "{{ node }}")
    schematic=$(just talos schematic-id "$role")
    # Render into variables first: a failure inside <(...) would go unnoticed and
    # patch with an empty file.
    secrets=$(just talos secrets)
    base=$(just template "{{ source_directory() }}/machineconfig.yaml.j2" - -D schematic="$schematic" -D talos_version="{{ talos_version }}" -D kubernetes_version="{{ kubernetes_version }}" <<<"$secrets")
    role_patch=$(just template "{{ source_directory() }}/${role}.yaml.j2" - -D kubernetes_version="{{ kubernetes_version }}" <<<"$secrets")
    node_patch=$(just template "{{ source_directory() }}/nodes/${role}/{{ node }}.yaml.j2")
    talosctl machineconfig patch <(printf '%s\n' "$base") \
        --patch @<(printf '%s\n' "$role_patch") \
        --patch @<(printf '%s\n' "$node_patch")

[doc("Dry-run a node's rendered config against what is applied")]
diff node:
    #!/usr/bin/env bash
    set -euo pipefail
    ip=$(just talos node-ip "{{ node }}")
    just talos render "{{ node }}" | talosctl -n "$ip" apply-config --dry-run --mode=auto -f /dev/stdin

[confirm('Apply Talos config to the node? [y/N]')]
[doc("Render and apply a node's machine config (pass --insecure or --mode=... as args)")]
apply-node node *args:
    #!/usr/bin/env bash
    set -euo pipefail
    ip=$(just talos node-ip "{{ node }}")
    just talos render "{{ node }}" | talosctl -n "$ip" apply-config -f /dev/stdin {{ args }}

[confirm('Upgrade Talos on the node? [y/N]')]
[doc('Upgrade Talos on a single node')]
upgrade-node node:
    #!/usr/bin/env bash
    set -euo pipefail
    ip=$(just talos node-ip "{{ node }}")
    schematic=$(just talos schematic-id "$(just talos role "{{ node }}")")
    talosctl -n "$ip" upgrade --image="factory.talos.dev/metal-installer/${schematic}:{{ talos_version }}" --timeout=10m

[confirm('Upgrade Kubernetes across the cluster? [y/N]')]
[doc('Upgrade Kubernetes cluster-wide')]
upgrade-k8s:
    #!/usr/bin/env bash
    set -euo pipefail
    controller=$(talosctl config info -o yaml | yq -r '.endpoints[0]')
    talosctl -n "$controller" upgrade-k8s --to {{ kubernetes_version }}

[confirm('DESTRUCTIVE: reset all nodes to maintenance mode? [y/N]')]
[doc('Reset nodes back to maintenance mode (DESTROYS the cluster)')]
reset:
    #!/usr/bin/env bash
    set -euo pipefail
    nodes=$(talosctl config info -o yaml | yq -r '.nodes | join(" ")')
    talosctl -n "$nodes" reset --reboot --graceful=false --wait=false
