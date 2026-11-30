#!/usr/bin/env bash
# Persistent storage on the provider: k3s local-path exposed as class beta3.
# The inventory operator only counts a class that is named beta1/2/3 AND labelled akash.network=true.
# On-chain attributes: abakosd tx provider update (capabilities/storage/1/class=beta3, .../persistent=true).
set -euo pipefail
kubectl apply -f - <<SC
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: beta3
  labels:
    akash.network: "true"
provisioner: rancher.io/local-path
reclaimPolicy: Retain
volumeBindingMode: WaitForFirstConsumer
SC
