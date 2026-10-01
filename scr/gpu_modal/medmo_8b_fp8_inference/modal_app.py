"""Deploy with: modal deploy -m scr.gpu_modal.medmo_8b_fp8_inference.modal_app."""

from pathlib import Path
import subprocess

import modal

from ..shared.model_files import validate_model_artifacts
from ..shared.server_process import stop_server_process, wait_for_server
from .config import MODEL_PATH, PORT, MedMoServingConfig

app = modal.App("medmo-8b-fp8-inference")
image = modal.Image.from_dockerfile(Path(__file__).with_name("Dockerfile"))
volume = modal.Volume.from_name("medmo-model")
config = MedMoServingConfig.from_env()


@app.server(image=image, volumes={"/weights": volume}, port=PORT, env=config.environment(), **config.server_options())
class MedMoServer:
    @modal.enter()
    def start(self) -> None:
        runtime_config = MedMoServingConfig.from_env()
        validate_model_artifacts(Path(MODEL_PATH))
        print("medmo_lifecycle=model_artifacts_validated", flush=True)
        self.process = subprocess.Popen(runtime_config.sglang_command(), start_new_session=True)
        print("medmo_lifecycle=engine_process_launched", flush=True)
        try:
            wait_for_server(self.process, PORT, runtime_config.startup_timeout, engine="SGLang")
            print("medmo_lifecycle=local_health_passed", flush=True)
        except BaseException:
            stop_server_process(self.process)
            raise
        print("medmo_lifecycle=enter_returning", flush=True)

    @modal.exit()
    def stop(self) -> None:
        stop_server_process(getattr(self, "process", None))
