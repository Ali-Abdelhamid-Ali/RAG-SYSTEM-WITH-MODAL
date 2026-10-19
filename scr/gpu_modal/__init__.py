"""Separately deployed Modal model services and the model gateway.

A package marker only: importing it imports nothing, so pure-configuration
modules below it stay importable without the Modal SDK.  The legacy
``gpu_function`` decorator and its ``PRESETS`` table were removed on
2026-10-06; ``docs/modal-retired-gpu-profiles.md`` records the profiles.
"""
