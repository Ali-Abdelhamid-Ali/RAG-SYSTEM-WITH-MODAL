"""Compatibility names derived from the single deployment manifest."""
from scr.gpu_modal.manifest import load_manifest

_POLICY = load_manifest()
TABLE_SOURCE = 'infrastructure/modal/manifest.toml'
SERVING_APPS = (_POLICY.app_name,)
LIVE_APP = _POLICY.app_name
INTENTIONALLY_NOT_RECREATED = {}
ENDPOINT_VARIABLES = {'MEDMO_SERVER_URL': LIVE_APP}
ENDPOINT_ROUTES = {'MEDMO_SERVER_URL': '/v1/chat/completions'}
PROXY_TOKEN_VARIABLE = 'MODAL_PROXY_TOKEN'
PROXY_TOKEN_LABEL = 'university-generation-gateway'
AUXILIARY_APPS = ()
PREPARATION_APPS = ()
RETIRED_APPS = ('rag-query-path-inference', 'medmo-8b-fp8-inference')
VOLUMES = ('medmo-model',)
SECRETS = ()
VOLUME_FOLDERS = {'medmo-model': ('MedMO-8B-FP8',)}
VOLUME_FILES: dict[tuple[str, str], tuple[str, ...] | None] = {
    ("medmo-model", "MedMO-8B-FP8"): (
        "README.md",
        "added_tokens.json",
        "chat_template.jinja",
        "config.json",
        "generation_config.json",
        "merges.txt",
        "model-00001-of-00003.safetensors",
        "model-00002-of-00003.safetensors",
        "model-00003-of-00003.safetensors",
        "model.safetensors.index.json",
        "preprocessor_config.json",
        "recipe.yaml",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "video_preprocessor_config.json",
        "vocab.json",
    ),
}

SNAPSHOT_IGNORE_PATTERNS = ('onnx/*', 'imgs/*')
UNSERVED_PATHS = {'rag-models': {'source/bge-m3': 'local retrieval only',
                               'source/bge-reranker-v2-m3': 'local retrieval only'}}
PREPARE2_APP = 'university-generation-prepare'
PREPARE2_MANIFEST_SUFFIX = '.prepare2.json'
CITATIONS = {LIVE_APP: TABLE_SOURCE, 'medmo-model': 'scr/gpu_modal/query_path_inference/deployment.py'}
