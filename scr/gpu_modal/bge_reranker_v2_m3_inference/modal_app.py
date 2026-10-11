"""Deploy with: modal deploy -m scr.gpu_modal.bge_reranker_v2_m3_inference.modal_app."""

from pathlib import Path
import subprocess

import modal

from ..shared.modal_config import HttpServiceConfig
from ..shared.model_files import validate_model_artifacts
from .model_provenance import validate_pinned_model_provenance
from ..shared.server_process import stop_server_process, wait_for_server

PORT = 8000
MODEL_PATH = "/models/source/bge-reranker-v2-m3"
PREFIX = "RERANKER_SERVER"
app = modal.App("bge-reranker-v2-m3-inference")
image = modal.Image.from_dockerfile(Path(__file__).with_name("Dockerfile")).add_local_file(
    Path(__file__).with_name("http_server.py"), remote_path="/app/http_server.py", copy=True
)
volume = modal.Volume.from_name("rag-models")
config = HttpServiceConfig.from_env(PREFIX)


@app.server(image=image, volumes={"/models": volume}, port=PORT, env={
    **config.environment(PREFIX), "MODEL_PATH": MODEL_PATH,
}, **config.server_options())
class BGERerankerServer:
    @modal.enter()
    def start(self) -> None:
        validate_model_artifacts(Path(MODEL_PATH))
        validate_pinned_model_provenance(Path(MODEL_PATH))
        self.process = subprocess.Popen([
            "python", "/app/http_server.py",
        ], start_new_session=True)
        try:
            wait_for_server(self.process, PORT, config.startup_timeout, engine="BGE reranker service")
        except BaseException:
            stop_server_process(self.process)
            raise

    @modal.exit()
    def stop(self) -> None:
        stop_server_process(getattr(self, "process", None))
