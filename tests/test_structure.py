from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RepositoryStructureTest(unittest.TestCase):
    def test_required_files(self) -> None:
        required = [
            'README.md',
            'pyproject.toml',
            'LICENSE',
            'api/server.py',
            'api/a3_server.py',
            'src/path_planning/navigation_server.py',
            'src/path_planning/multi_route_planner.py',
            'web/index.html',
            'web/app.js',
            'web/styles.css',
            'web/multi-route-api.js',
            'web/performance-dashboard.js',
            'docs/A4_可视化实现说明.docx',
            'docs/A4_用户手册.docx',
            'docs/A4_系统设计文档.docx',
            'docs/A4_自测与修复记录.docx',
            'data/metadata.json',
        ]
        missing = [name for name in required if not (ROOT / name).exists()]
        self.assertEqual([], missing)

    def test_server_entry_uses_src_package(self) -> None:
        text = (ROOT / 'api/server.py').read_text(encoding='utf-8')
        self.assertIn('src.path_planning.navigation_server', text)

    def test_frontend_uses_relative_assets(self) -> None:
        html = (ROOT / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn('app.js', html)
        self.assertIn('styles.css', html)
        self.assertTrue((ROOT / 'web/assets/leaflet').is_dir())

    def test_large_artifacts_are_not_committed(self) -> None:
        forbidden = [
            'data/server/guangdong-roads.sqlite',
            'data/ch-cache/g4-guangdong-ch.cache',
            'desktop-release',
            'releases',
            'a3-runtime',
            'a2-runtime',
        ]
        present = [name for name in forbidden if (ROOT / name).exists()]
        self.assertEqual([], present)


if __name__ == '__main__':
    unittest.main()
