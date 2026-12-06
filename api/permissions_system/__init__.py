"""Astra Permissions System (Server-Berechtigungen)

- Zentrale Modul-Konfiguration
- Checker/Prüflogik (Guild/Channel/Bot)
- Audit-Repository
- Flask-Router für die API-Endpunkte

Hinweis: Dieses Paket integriert sich in die bestehende Flask‑Architektur
und nutzt vorhandene Komponenten (api.auth, api.db, api.guild_state, utils.ipc_server).
"""

__all__ = [
    "config",
    "schemas",
    "checker",
    "audit",
]
