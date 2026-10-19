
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
        "raven-service-auth @ file:///home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/raven_service_auth-0.2.0-py3-none-any.whl#sha256=db0afc09a8600f854e2ce15782d70cb0eb0512d82d9b7470b5d059af4d4c6fc5",
        "websockets>=10,<17",
        "http-message-signatures>=2.0.1,<3.0",
        "requests>=2.31,<3.0",
        "redis>=5,<8",
        "typing_extensions>=4.16,<5",
    ],
)
