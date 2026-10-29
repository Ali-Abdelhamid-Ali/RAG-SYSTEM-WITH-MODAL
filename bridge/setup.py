from pathlib import Path

from setuptools import find_packages, setup


setup(
    name="raven_chat_bridge",
    version="0.1.0",
    description="Scoped Raven student-chat bridge",
    author="University",
    packages=find_packages(),
    include_package_data=True,
    zip_safe=False,
    python_requires=">=3.12",
    install_requires=[
        "raven-service-auth @ file:///home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/raven_service_auth-0.1.2-py3-none-any.whl#sha256=0f39184cfbeee3c60f23083c7327221f2a44841690a15ec1a695352ad65e72d9",
        "websockets>=10,<17",
        "http-message-signatures>=2.0.1,<3.0",
        "requests>=2.31,<3.0",
        "redis>=5,<8",
        "typing_extensions>=4.16,<5",
        # Preserve this reviewed native bench environment; no new app imports.
        "openai==3.35.1",
        "starlette==1.9.0",
    ],
)
