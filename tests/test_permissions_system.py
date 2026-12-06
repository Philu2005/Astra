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


if __name__ == "__main__":
    unittest.main()
