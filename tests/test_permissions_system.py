import unittest
from flask.testing import FlaskClient

from api.app import create_app


class PermissionsSystemTests(unittest.TestCase):
    def setUp(self):
        self.api_key = "test_key"
        self.app = create_app(config={
            "ASTRA_INTERNAL_API_KEY": self.api_key,
            "TESTING": True,
        })
        self.client: FlaskClient = self.app.test_client()
        self.auth = {"Authorization": f"Bearer {self.api_key}"}

    def _post_full_sync(self, guilds: list[dict]):
        payload = {
            "mode": "full_snapshot",
            "last_updated": "2026-01-01T00:00:00+00:00",
            "stats": {"users": 0, "guilds": len(guilds), "commands": 0},
            "guilds": guilds,
        }
        res = self.client.post("/guild-sync", headers=self.auth, json=payload)
        self.assertEqual(res.status_code, 200)

    @staticmethod
    def _guild_with_admin(gid: int = 1141116981697859736) -> dict:
        ADMIN = 1 << 3
        return {
            "id": str(gid),
            "name": "GuildWithAdmin",
            "owner_id": "999",
            "member_count": 2,
            "channels": [],
            "roles": [
                {"id": "10", "name": "@everyone", "position": 0, "permissions": {"administrator": False, "manage_guild": False}, "permissions_value": 0},
                {"id": "42", "name": "BotTop", "position": 10, "permissions": {"administrator": True, "manage_guild": True}, "permissions_value": ADMIN},
            ],
            "members": [
                {"id": "999", "permissions": {"administrator": True, "manage_guild": True}},
            ],
            "me": {
                "id": "1234567890",
                "roles": ["10", "42"],
                "permissions": int(ADMIN),
            },
        }

    def test_summary_ok_with_admin(self):
        gid = 1141116981697859736
        self._post_full_sync([self._guild_with_admin(gid)])
        # force bypass cache just in case
        r = self.client.get(f"/api/servers/{gid}/permissions/summary?force=1", headers=self.auth)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["overall"]["status"], "ok")
        for m in data["modules"]:
            self.assertEqual(m["status"], "ok")
            self.assertEqual(m["missing"], [])

    def test_details_has_only_permission_checks_and_no_channel_warnings_with_admin(self):
        gid = 1141116981697859736
        self._post_full_sync([self._guild_with_admin(gid)])
        for module in ("tickets", "moderation", "automations", "roles", "metrics"):
            r = self.client.get(f"/api/servers/{gid}/permissions/details?module={module}", headers=self.auth)
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            # Nur permission-Checks
            self.assertTrue(all(chk["type"] == "permission" for chk in data.get("checks", [])))
            # Bei Admin keine Channel-Warnungen
            self.assertEqual(data.get("affectedResources"), [])

    def test_summary_424_without_me(self):
        gid = 1141116981697859736
        # Snapshot ohne me -> sollte 424 liefern
        guild = self._guild_with_admin(gid)
        guild.pop("me", None)
        self._post_full_sync([guild])
        r = self.client.get(f"/api/servers/{gid}/permissions/summary", headers=self.auth)
        self.assertEqual(r.status_code, 424)

    def test_role_aggregation_used_even_if_me_permissions_differs(self):
        gid = 31415926
        ADMIN = 1 << 3
        guild = self._guild_with_admin(gid)
        # Verfälsche me.permissions absichtlich (0), Rollen enthalten aber ADMIN -> Aggregation muss gewinnen
        guild["me"]["permissions"] = 0
        self._post_full_sync([guild])
        r = self.client.get(f"/api/servers/{gid}/permissions/summary?force=1", headers=self.auth)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["overall"]["status"], "ok")
        self.assertIn("validation_discrepancy:me_permissions", data["overall"].get("issues", []))

    def test_multiple_roles_additive_permissions(self):
        gid = 27182818
        # Zwei Rollen, die zusammen required Rechte für 'roles' Modul (MANAGE_ROLES) und 'tickets' (VIEW_CHANNEL, SEND_MESSAGES) ergeben
        MANAGE_ROLES = 1 << 28
        VIEW_CHANNEL = 1 << 10
        SEND_MESSAGES = 1 << 11
        guild = {
            "id": str(gid),
            "name": "GuildMulti",
            "owner_id": "1",
            "member_count": 1,
            "channels": [],
            "roles": [
                {"id": str(gid), "name": "@everyone", "position": 0, "permissions": {"administrator": False, "manage_guild": False}, "permissions_value": VIEW_CHANNEL},
                {"id": "55", "name": "BotBase", "position": 5, "permissions": {"administrator": False, "manage_guild": False}, "permissions_value": SEND_MESSAGES},
                {"id": "77", "name": "BotMgr", "position": 7, "permissions": {"administrator": False, "manage_guild": False}, "permissions_value": MANAGE_ROLES},
            ],
            "members": [],
            "me": {"id": "bot", "roles": [str(gid), "55", "77"], "permissions": int(VIEW_CHANNEL | SEND_MESSAGES | MANAGE_ROLES)},
        }
        self._post_full_sync([guild])
        # Details für 'roles' -> sollte ok sein (MANAGE_ROLES vorhanden)
        r1 = self.client.get(f"/api/servers/{gid}/permissions/details?module=roles", headers=self.auth)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["status"], "ok")
        # Details für 'tickets' -> benötigt VIEW_CHANNEL und SEND_MESSAGES, beides vorhanden → ok
        r2 = self.client.get(f"/api/servers/{gid}/permissions/details?module=tickets", headers=self.auth)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["status"], "ok")


if __name__ == "__main__":
    unittest.main()
