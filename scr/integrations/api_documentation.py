"""Interactive API reference following the app's documentation policy."""

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse


def install_scalar_documentation(app: FastAPI) -> None:
    if not app.openapi_url:
        return

    from scalar_fastapi import AgentScalarConfig, get_scalar_api_reference

    @app.get("/scalar", include_in_schema=False, response_class=HTMLResponse)
    async def scalar_documentation(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        return get_scalar_api_reference(
            openapi_url=f"{root_path}{app.openapi_url}",
            title=app.title,
            telemetry=False,
            agent=AgentScalarConfig(disabled=True),
        )
