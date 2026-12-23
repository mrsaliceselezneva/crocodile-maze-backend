from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator


class AdminSchemaTests(SimpleTestCase):
    def test_management_contract_requires_jwt_and_separates_passwords_from_responses(self) -> None:
        schema = SchemaGenerator().get_schema(public=True)
        assert schema is not None
        paths = schema["paths"]
        for path, methods in paths.items():
            if path.startswith("/api/admin/"):
                for verb, operation in methods.items():
                    with self.subTest(path=path, verb=verb):
                        self.assertEqual(operation["security"], [{"jwtAuth": []}])
                        self.assertTrue({"401", "403"} <= operation["responses"].keys())
        self.assertNotIn("delete", paths["/api/admin/users/{id}/"])
        remove = paths["/api/admin/users/{id}/delete/"]["post"]
        self.assertTrue({"204", "400", "403", "404", "409"} <= remove["responses"].keys())
        self.assertTrue(remove["requestBody"]["required"])
        confirmation = schema["components"]["schemas"]["DeleteUser"]
        self.assertEqual(set(confirmation["required"]), {"username", "role", "registration_status"})
        for resource, page in (
            ("users", "UserPage"), ("items", "ItemPage"), ("monsters", "MonsterPage"),
        ):
            listing = paths[f"/api/admin/{resource}/"]["get"]
            params = {param["name"] for param in listing["parameters"]}
            self.assertTrue({"page", "page_size", "search", "ordering", "is_active"} <= params)
            content = listing["responses"]["200"]["content"]
            self.assertEqual(
                content["application/json"]["schema"]["$ref"], f"#/components/schemas/{page}"
            )

        models = schema["components"]["schemas"]
        action = models["MonsterAttack"]
        self.assertEqual(set(action["required"]), {"effect", "value", "speed"})
        self.assertNotIn("name", action["properties"])
        self.assertEqual(action["properties"]["description"]["maxLength"], 150)
        self.assertEqual(models["SpeedEnum"]["enum"], [1, 2])
        self.assertEqual(
            set(models["EffectEnum"]["enum"]),
            {"DAMAGE", "DEFENSE", "COLD_DAMAGE", "FIRE", "POISON", "HEAL", "DRAIN"},
        )
        self.assertIn("TEACHER", models["RoleEnum"]["enum"])
        for action in ("make-teacher", "make-student", "return-to-guest"):
            operation = paths[f"/api/admin/users/{{id}}/{action}/"]["post"]
            self.assertNotIn("requestBody", operation)
            self.assertTrue({"204", "404", "409"} <= operation["responses"].keys())
        for model in ("UserRow", "UserDetail"):
            self.assertNotIn("password", models[model]["properties"])
        for model in ("AdminUserCreate", "SetPassword"):
            self.assertTrue(models[model]["properties"]["password"]["writeOnly"])
        create = models["AdminUserCreate"]
        self.assertNotIn("role", create["required"])
        self.assertEqual(create["properties"]["role"]["default"], "STUDENT")
        self.assertEqual(models["UserCreationRoleEnum"]["enum"], ["STUDENT", "TEACHER"])
        requests = "/api/auth/registration-requests/{user_id}/"
        for path in (requests + "approve/", requests + "accept/", "/api/admin/users/{id}/approve/"):
            with self.subTest(path=path):
                decision = paths[path]["post"]
                self.assertEqual(decision["security"], [{"jwtAuth": []}])
                self.assertTrue({"204", "400", "401", "403"} <= decision["responses"].keys())
                body = decision["requestBody"]
                self.assertFalse(body.get("required"))
                self.assertEqual(
                    body["content"]["application/json"]["schema"]["$ref"],
                    "#/components/schemas/Admission",
                )
        self.assertEqual(models["Admission"]["properties"]["role"], create["properties"]["role"])
        self.assertNotIn("requestBody", paths[requests + "reject/"]["post"])
        self.assertNotIn("role", models["Registration"]["properties"])
        for path, model in (("items", "Item"), ("monsters", "Monster")):
            upload = paths[f"/api/admin/{path}/{{id}}/image/"]["put"]
            self.assertIn("multipart/form-data", upload["requestBody"]["content"])
            response = upload["responses"]["200"]["content"]["application/json"]["schema"]
            self.assertEqual(response["$ref"], f"#/components/schemas/{model}")
        self.assertEqual(models["ImageUpload"]["properties"]["image"]["format"], "binary")
