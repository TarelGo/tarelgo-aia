"""TarelGo AIA — plugin subsystem (v0.3.0).

Thin kernel, thick plugins. Public surface is the `manager` singleton:
    from ..plugins import manager
    manager.discover() / load(name) / unload(name) / enable(name) / disable(name)
"""
from .manager import manager  # noqa: F401
