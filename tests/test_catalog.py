import argparse
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import catalog


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.rules = catalog.load("rules")
        self.seed_count = len(catalog.load("seed"))
        self.baseline, _ = catalog.inventory({"sources": {}})

    def analyze(self, platform, **details):
        raw = {"id": "example", "title": "", **details}
        return catalog.analyze(platform, raw, self.rules, set())[1]

    def test_relevance_and_content_based_title(self):
        item = self.analyze("youtube", title="이거 모르고 가면 진짜 후회해요!",
                            description="드레스투어 오프숄더 드레스 부유방 커버", tags=["Shorts"])
        self.assertEqual(item["title"], "드레스투어 전 알아야 할 주의사항")
        self.assertEqual(item["status"], "published")
        self.assertIn("겨드랑이", item["keywords"])
        self.assertEqual(item["platform"], "shorts")
        unrelated = self.analyze("youtube", title="회사 생활 브이로그")
        self.assertEqual(unrelated["status"], "review")
        generic = self.analyze("youtube", title="결혼식 전날 이거 절대 하지 마세요")
        self.assertEqual(generic["title"], generic["originalTitle"])

    def test_seed_deduplication_and_overrides(self):
        seed_key = "yt:yhgTtVzNlPs"
        collected = self.analyze("youtube", title="헤어변형 소개", date="2025-02-01")
        state = {"sources": {seed_key: collected}}
        topics, _ = catalog.inventory(state)
        self.assertEqual(len(topics), len(self.baseline))
        topic = next(t for t in topics if any(source["url"].endswith("/yhgTtVzNlPs") for source in t["sources"]))
        self.assertEqual(topic["date"], collected["date"])
        real_load = catalog.load

        def load(name):
            if name == "overrides":
                return {"items": {seed_key: {"title": "수동 제목", "platform": "shorts",
                                             "categories": ["웨딩홀"]}}, "topics": {}}
            return real_load(name)

        with patch.object(catalog, "load", side_effect=load):
            topics, _ = catalog.inventory(state)
        topic = next(t for t in topics if t["title"] == "수동 제목")
        self.assertEqual(topic["categories"], ["웨딩홀"])
        self.assertIn("/shorts/", topic["sources"][0]["url"])

    def test_group_cross_platform_only_with_matching_evidence(self):
        title = "웨딩촬영 헤어변형 준비할 때 알아야 할 점"
        yt = self.analyze("youtube", title=title)
        ig = self.analyze("instagram", description=title + "\n게시물 본문",
                          permalink="https://www.instagram.com/reel/example/")
        matching = {"yt:example": yt, "ig:example": ig}
        topics, _ = catalog.inventory({"sources": matching})
        self.assertEqual(len(topics), len(self.baseline) + 1)
        self.assertEqual(sum(len(topic["sources"]) == 2 for topic in topics),
                         sum(len(topic["sources"]) == 2 for topic in self.baseline) + 1)
        ig["categories"] = ["신혼여행"]
        topics, _ = catalog.inventory({"sources": matching})
        self.assertEqual(len(topics), len(self.baseline) + 2)

    def test_partial_failure_preserves_old_data_and_date(self):
        old = self.analyze("youtube", title="웨딩촬영 헤어변형", date="2025-01-01")
        state = {"sources": {"yt:old": old}, "status": {}, "lastUpdated": "2025-01-01"}

        def load(name):
            return copy.deepcopy(state) if name == "state" else self.rules if name == "rules" else []

        def fail(_):
            yield {"id": "new", "title": "웨딩홀 비용"}
            raise OSError("credential-bearing output")

        with tempfile.TemporaryDirectory() as directory:
            with (patch.dict(os.environ, {"YOUTUBE_API_KEY": "fake", "INSTAGRAM_ACCESS_TOKEN": "fake"}, clear=True),
                  patch.object(catalog, "CATALOG", Path(directory)),
                  patch.object(catalog, "load", side_effect=load),
                  patch.object(catalog, "youtube_items", fail),
                  patch.object(catalog, "instagram_items", return_value=iter([
                      {"id": "new", "title": "", "description": "하객 축의금 꿀팁",
                       "permalink": "https://www.instagram.com/reel/new/"}
                  ]))):
                result = catalog.refresh(argparse.Namespace(backfill=True, summary=None))
            saved = json.loads((Path(directory) / "state.json").read_text())
        self.assertTrue(result)
        self.assertEqual(saved["lastUpdated"], state["lastUpdated"])
        self.assertEqual(saved["sources"]["yt:old"], old)
        self.assertNotIn("yt:new", saved["sources"])
        self.assertIn("ig:new", saved["sources"])

    def test_cached_published_instagram_post_is_not_public(self):
        cached = {
            "platform": "instagram", "status": "published",
            "url": "https://www.instagram.com/p/CachedPost1/",
            "title": "웨딩촬영 준비", "categories": ["스튜디오"], "keywords": ["웨딩촬영"],
        }
        topics, _ = catalog.inventory({"sources": {"ig:CachedPost1": cached}})
        self.assertNotIn(cached["url"], {s["url"] for t in topics for s in t["sources"]})
        self.assertEqual(len(topics), len(self.baseline))

    def test_instagram_items_accepts_only_reel_permalinks(self):
        links = [
            "https://www.instagram.com/p/FeedPost001/",
            "https://instagram.com/duma.toon/reel/ProfileReel/",
            "https://www.instagram.com/tv/OldVideo001/",
            "https://www.instagram.com/reel/DirectReel1/",
        ]
        responses = [
            {"username": "duma.toon", "user_id": "123"},
            {"data": [{"id": str(i), "permalink": link, "media_type": "VIDEO"}
                      for i, link in enumerate(links)]},
        ]
        with (patch.dict(os.environ, {"INSTAGRAM_ACCESS_TOKEN": "fake"}, clear=True),
              patch.object(catalog, "api", side_effect=responses)):
            items = list(catalog.instagram_items(False))
        self.assertCountEqual([item["id"] for item in items], ["ProfileReel", "DirectReel1"])

    def test_official_youtube_pagination_and_metadata(self):
        def api(url, params):
            endpoint = url.rsplit("/", 1)[1]
            if endpoint == "channels":
                self.assertEqual(params["forHandle"], "@듬아")
                return {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "upload-list"}}}]}
            if endpoint == "playlistItems":
                second = params.get("pageToken") == "next"
                return {
                    "items": [{"contentDetails": {"videoId": "second" if second else "first"}}],
                    **({} if second else {"nextPageToken": "next"}),
                }
            return {"items": [{"id": params["id"], "status": {"privacyStatus": "public"},
                               "snippet": {"title": "웨딩홀", "description": "본문"},
                               "contentDetails": {"duration": "PT2M"}}]}

        with (patch.dict(os.environ, {"YOUTUBE_API_KEY": "fake"}, clear=True),
              patch.object(catalog, "api", side_effect=api)):
            self.assertEqual([raw["id"] for raw in catalog.youtube_items(True)], ["first", "second"])

    def test_legacy_and_new_categories(self):
        legacy = ["웨딩네일", "웨딩뷰티", "청첩장", "하객·축의금"]
        self.assertEqual(catalog.current_categories(legacy, ["축의대"], self.rules),
                         ["웨딩뷰티", "하객", "축의금"])
        self.assertEqual(catalog.current_categories(["하객·축의금"], ["축의금"], self.rules),
                         ["축의금"])
        cases = {
            "촬영드레스": ["드레스", "스튜디오"],
            "웨딩촬영 포즈": ["스튜디오", "포즈"],
            "신랑 예복": ["신랑정장"],
            "웨딩네일": ["웨딩뷰티"],
            "모바일 청첩장": ["하객"],
            "축의금": ["축의금"],
            "본식 식순": ["본식"],
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(self.analyze("youtube", title=title)["categories"], expected)

    def test_registration_order_and_view_counts(self):
        item = self.analyze("youtube", title="웨딩홀 계약", date="2024-01-01")
        item.update(registeredAfter=self.seed_count, registeredAt="2026-12-02T00:00:00+00:00")
        topics, _ = catalog.inventory({"sources": {"yt:example": item}, "views": {"yt:example": 42}})
        self.assertEqual(topics[0]["title"], "웨딩홀 계약")
        self.assertEqual(topics[0]["sources"][0]["views"], 42)
        # The last seed can be a retained feed-only post with no public Reel.
        self.assertEqual(topics[1:], self.baseline)

    def test_youtube_views_accepts_zero_and_skips_missing_counts(self):
        data = {"items": [{"id": "zero", "statistics": {"viewCount": "0"}}, {"id": "unknown"}]}
        with patch.object(catalog, "api", return_value=data) as api:
            self.assertEqual(catalog.youtube_views(["yt:zero", "yt:unknown", "ig:other"], "fake"),
                             {"yt:zero": 0})
        self.assertEqual(api.call_args.args[1]["id"], "unknown,zero")

    def test_build_excludes_originals_and_reviews(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog.build(Path(directory))
            payload = json.loads((Path(directory) / "data.json").read_text())
            self.assertEqual(len(payload["topics"]), len(self.baseline))
            self.assertEqual(len(payload["categories"]), 17)
            self.assertNotIn("originalTitle", json.dumps(payload))
            self.assertEqual({p.name for p in Path(directory).iterdir()},
                             {"index.html", "style.css", "app.js", "search.mjs", "data.json"})


if __name__ == "__main__":
    unittest.main()
