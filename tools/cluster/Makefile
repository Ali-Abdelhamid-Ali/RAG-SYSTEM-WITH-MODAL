# Invoke from repo root: make -C tools/cluster PY="/path/to/venv/bin/python" <target>
.NOTPARALLEL:
PY ?= python3
OVERLAY ?= local-k3s
STEPS := cluster-up platform secrets data migrate qdrant-init app smoke chaos backup upgrade rollback cluster-down
.PHONY: $(STEPS) render
$(STEPS):
	@"$(PY)" cluster.py $@ --overlay $(OVERLAY)
render:
	@kubectl kustomize --enable-helm ../../infrastructure/k8s/overlays/$(OVERLAY)
