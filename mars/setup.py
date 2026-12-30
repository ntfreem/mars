"""
MARS (Multi API Router Service)

A pip-installable agent that gives an AI model (Anthropic Claude) tool-calling access
to the endpoints of the APIs it is configured with. It ships configured for Cardano:
the Gridscan API, the BridgeBot knowledge base and the Midnight redemption schedule.
"""
from setuptools import setup, find_packages

with open("README.md", encoding="utf-8") as f:
    long_description = f.read()

setup(
    name="mars",
    version="1.0.0",
    description="MARS (Multi API Router Service): an AI agent that answers questions by calling the APIs it is given",
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="BitBot Pro",
    url="https://github.com/ntfreem/mars",
    packages=find_packages(include=["mars", "mars.*"]),  # not tests/
    python_requires=">=3.10",
    install_requires=[
        "anthropic>=0.40.0",
        "httpx>=0.25.0",
        "litellm>=1.0.0",
        "fastapi>=0.100.0",
        "uvicorn>=0.23.0",
        "pydantic>=2.0.0",
        "pyyaml>=6.0",
    ],
    extras_require={
        "dev": ["pytest", "pytest-asyncio", "black", "ruff"],
        "emergent": ["emergentintegrations"],
    },
    entry_points={
        "console_scripts": [
            "mars-cli=mars.cli:cli",
        ],
    },
    classifiers=[
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
        "Topic :: Software Development :: Libraries",
        "Topic :: Scientific/Engineering :: Artificial Intelligence",
    ],
)
