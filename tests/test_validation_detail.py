"""422 的 `detail` 必须**点名字段**，而且两条来源必须同形。

同一个状态码有两条产生路径：

  * pydantic 体校验（`post_turn` 里手工组装）；
  * 语义校验（`_validation_payload`：缺身份、ctx_id 非法等）。

早先两条各写各的 —— 一条 `缺少必填字段: goal`，一条写死 `缺少必填字段`。
只取 `detail` 的透传层（上游就是这样）于是有时看得见字段名、有时看不见，
而"哪个字段"正是排障唯一需要的信息。
"""
from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

import serve

P = {"user_id": "u", "tenant": "acme", "roles": ["sre"], "scopes": ["runtime:run"]}


class TestValidationDetail(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(serve.create_app())

    def _detail(self, body: dict) -> str:
        r = self.client.post("/v1/turns", json=body)
        self.assertEqual(r.status_code, 422, r.text)
        return r.json()["detail"]

    def test_missing_goal_names_field(self) -> None:
        self.assertIn("goal", self._detail({"principal": P}))

    def test_missing_identity_names_fields(self) -> None:
        """语义校验那条：**必须**也带名字（早先这里是裸的）。"""
        detail = self._detail({"goal": "x"})
        self.assertIn("principal", detail)

    def test_invalid_value_names_field(self) -> None:
        """值不合法（不是缺失）也要点名，否则用户不知道该改哪个。"""
        self.assertIn("goal", self._detail({"goal": "", "principal": P}))

    def test_shape_is_consistent(self) -> None:
        """两条路径的 detail 都不能是裸那句 —— 否则透传层退回不可读。"""
        for body in ({"principal": P}, {"goal": "x"}, {"goal": "", "principal": P}):
            body_ = self.client.post("/v1/turns", json=body).json()
            self.assertNotEqual(body_["detail"], "缺少必填字段", body_)
            self.assertTrue(body_["fields"], "fields[] 不能为空")


if __name__ == "__main__":
    unittest.main(verbosity=2)
