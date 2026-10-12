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
    install_requires=[
        "websockets>=10,<17",
        "http-message-signatures>=2.0.1,<3.0",
        "requests>=2.31,<3.0",
        "redis>=5,<8",
    ],
)
