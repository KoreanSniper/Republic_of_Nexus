"""실제 Discord·환경 파일 없이 겨울 역할 생성과 ID 출력을 검사한다."""

from collections import Counter
from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('winter_roles', ROOT / 'create_winter_roles.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeRole:
    """역할 순위·색상 변경을 재현하는 네트워크 없는 역할이다."""

    def __init__(self, ident, name, color=0):
        """가짜 식별자와 기본 색상을 저장한다."""
        self.id, self.name = ident, name
        self.colour = NS(value=color)
        self.managed = False
        self.edit = AsyncMock()

    def is_default(self):
        """테스트 상품 역할은 기본 역할이 아님을 표시한다."""
        return False

    def __ge__(self, other):
        """테스트 상품 역할은 봇 역할 아래에 있도록 비교한다."""
        return False


class WinterRoleTests(unittest.IsolatedAsyncioTestCase):
    """40개 명세·ID·재사용·권한을 가짜 서버로 확인한다."""

    def guild(self, roles):
        """역할 생성 시 서버 목록에 즉시 추가하는 가짜 API를 만든다."""
        async def create(**kwargs):
            """원격 요청 없이 가짜 역할을 생성한다."""
            role = FakeRole(1000 + len(roles), kwargs['name'], kwargs['colour'].value)
            roles.append(role)
            return role
        return NS(me=NS(guild_permissions=NS(manage_roles=True), top_role=object()),
                  fetch_roles=AsyncMock(return_value=roles), create_role=AsyncMock(side_effect=create))

    async def test_all_roles_colors_ids_and_no_duplicate_on_repeat(self):
        """열 지역 네 개씩 생성하고 재실행 시 같은 ID 40개를 재사용한다."""
        roles = []
        guild = self.guild(roles)
        output = io.StringIO()
        with redirect_stdout(output):
            first = await module.provision_roles(guild)
            second = await module.provision_roles(guild)
        self.assertEqual(first, second)
        self.assertEqual(guild.create_role.await_count, 40)
        self.assertEqual(Counter(row['region'] for row in first), {region: 4 for region in range(1, 11)})
        self.assertEqual(first[0]['name'], '❄️ㅣ첫눈의 방문자')
        self.assertEqual(first[-1]['color'], '#B8C0FF')
        self.assertTrue(all(row['role_id'] in output.getvalue() for row in first))
        self.assertTrue(all(call.kwargs['permissions'].value == 0 for call in guild.create_role.await_args_list))

    async def test_existing_role_color_updated(self):
        """기존 역할 ID를 유지하면서 요청 색상을 적용한다."""
        role = FakeRole(55, '❄️ㅣ첫눈의 방문자')
        guild = self.guild([role])
        with redirect_stdout(io.StringIO()):
            result = await module.provision_roles(guild)
        self.assertEqual(result[0]['role_id'], '55')
        self.assertEqual(role.edit.await_args.kwargs['colour'].value, 0xD6EAF8)
        self.assertEqual(guild.create_role.await_count, 39)

    async def test_duplicate_names_stop_before_creating(self):
        """이미 이름이 중복돼 있으면 임의 역할을 고르거나 추가 생성하지 않는다."""
        guild = self.guild([FakeRole(1, '❄️ㅣ첫눈의 방문자'), FakeRole(2, '❄️ㅣ첫눈의 방문자')])
        with self.assertRaises(ValueError):
            await module.provision_roles(guild)
        guild.create_role.assert_not_awaited()

    async def test_missing_manage_roles_permission(self):
        """역할 관리 권한이 없으면 서버 수정 요청을 보내지 않는다."""
        guild = self.guild([])
        guild.me.guild_permissions.manage_roles = False
        with self.assertRaises(ValueError):
            await module.provision_roles(guild)
        guild.create_role.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
