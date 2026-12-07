"""비밀 파일과 운영 데이터 없이 공개 설정의 파일·실행 경로를 검증한다."""

import tempfile
import unittest
from pathlib import Path

from orbit_main import PATH_SETTINGS, runtime_config, runtime_paths
from util.member_notice_image import card_font


class RuntimePathTests(unittest.TestCase):
    """루트 설정 우선·상대/절대 경로·실행 파일 검색·글꼴 안내를 검사한다."""

    def test_no_legacy_file_required(self):
        """이전 config/orbit.json 없이도 모든 기본 경로를 구성한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = runtime_config({"NEXUS_GUILD_ID":"99"}, root)
            for name, (_, default) in PATH_SETTINGS.items():
                expected = default if name in ("ffmpeg", "ffprobe") else str((root/default).resolve())
                self.assertEqual(config[name], expected)
            self.assertFalse((root/"config/orbit.json").exists())

    def test_all_public_overrides_and_relative_executables(self):
        """모든 공개 경로 설정과 공백이 있는 상대 실행 파일 경로를 적용한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = {key:f"custom folder/{name}" for name,(key,_) in PATH_SETTINGS.items()}
            public["NEXUS_GUILD_ID"] = "99"
            config = runtime_config(public, root)
            for name in PATH_SETTINGS:
                self.assertEqual(config[name], str((root/f"custom folder/{name}").resolve()))

    def test_absolute_and_path_commands(self):
        """절대 경로는 유지하고 ffmpeg 같은 실행 이름은 PATH 검색용으로 보존한다."""
        with tempfile.TemporaryDirectory() as directory:
            absolute = str(Path(directory)/"anthem.mp3")
            config = runtime_paths({"ORBIT_ANTHEM_PATH":absolute,"ORBIT_FFMPEG_PATH":"ffmpeg.exe"})
            self.assertEqual(config["anthem_path"], absolute)
            self.assertEqual(config["ffmpeg"], "ffmpeg.exe")
            self.assertEqual(config["ffprobe"], "ffprobe")

    def test_invalid_path_identifies_setting(self):
        """비어 있거나 잘못된 경로는 해당 공개 키로 수정 위치를 안내한다."""
        for name, (key, _) in PATH_SETTINGS.items():
            for value in ("", "  ", [], None):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, key):
                        runtime_paths({key:value})

    def test_custom_card_font_path_and_error(self):
        """기존 글꼴 경로를 직접 지정하고 잘못된 경로의 설정 키를 확인한다."""
        automatic = card_font(20)
        custom = card_font(20, configured_path=automatic.path)
        self.assertEqual(custom.path, automatic.path)
        with self.assertRaisesRegex(RuntimeError, "CARD_FONT_BOLD_PATH"):
            card_font(20, bold=True, configured_path="missing-font-for-test.ttf")
