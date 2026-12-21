import json
import socket
import unittest
from unittest.mock import patch

import network
import providers
from network import IG, DY, Problem, checked_url, destination, resolve, source


class NetworkTests(unittest.TestCase):
    def test_share_text_and_canonical_urls(self):
        self.assertEqual(source("点这里 https://v.douyin.com/Ab-c_D/。复制打开"), (DY, "https://v.douyin.com/Ab-c_D/"))
        self.assertEqual(source("https://www.douyin.com/video/123456?share=abc"), (DY, "https://www.iesdouyin.com/share/video/123456/"))
        self.assertEqual(source("测试 https://instagram.com/user/reel/ABC_9/?igsh=123 链接"),
                         (IG, "https://www.instagram.com/reel/ABC_9/"))
        for text in ("http://example.com", "https://xhslink.com/abc", "not a url", "https://instagram.com/name/",
                     "https://instagram.com/p/abc https://v.douyin.com/xyz", "https://www.instagram.com/p/abc/other",
                     "file:///tmp", "https://v.douyin.com/abc?next=http://example.org"):
            with self.subTest(text=text), self.assertRaises(Problem):
                source(text)

    def test_chat_formatted_single_share(self):
        link = "https://www.instagram.com/reel/Test_123/?share=abcd"
        self.assertEqual(source(f"[{link}]({link})"), (IG, "https://www.instagram.com/reel/Test_123/"))
        self.assertEqual(source(r"复制打开抖音 https\://v.douyin.com/AbCde/ 分享"),
                         (DY, "https://v.douyin.com/AbCde/"))
        with self.assertRaises(Problem):
            source(f"[{link}](https://v.douyin.com/AbCde/)")
        with self.assertRaisesRegex(Problem, "作品原链接"):
            source("https://www.instagram.com/share/reel/abc123/")

    def test_closed_whitelist_including_credentials_and_nonstandard_ports(self):
        for url in ("http://127.0.0.1/video/123456", "https://www.douyin.com:81/video/123456",
                    "https://www.douyin.com.evil.test/video/123456", "https://a@www.instagram.com/p/ab/",
                    "https://localhost\\@www.instagram.com/p/ab", "https://[::1]/", "ftp://instagram.com/p/a/",
                    "https://www.instagram.com%2f.example.org/p/aa"):
            with self.subTest(url=url), self.assertRaises(Problem):
                source(url)
        with self.assertRaises(Problem):
            destination("https://badcdninstagram.com/a", IG, media=True)
        with self.assertRaises(Problem):
            destination("https://v.douyin.com/a", IG)

    def test_dns_rejects_nonpublic_mixed_records_and_pins_connections(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        for ip in ("192.168.1.1", "10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1",
                   "::1", "fc00::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "224.0.0.1"):
            answer = [public, (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]
            with self.subTest(ip=ip), patch("socket.getaddrinfo", return_value=answer), self.assertRaises(Problem) as blocked:
                resolve("www.instagram.com", 443)
            self.assertEqual(blocked.exception.code, "DNS_BLOCKED")
        with patch("socket.getaddrinfo", return_value=[public]) as lookup, patch("socket.socket") as sock:
            conn = network.connect(checked_url("https://www.instagram.com/"))
            conn._create_connection(("www.instagram.com", 443), 1)
            self.assertEqual(conn.host, "www.instagram.com")
            sock.return_value.connect.assert_called_once_with(public[-1])
            self.assertEqual(lookup.call_count, 1)

    def test_redirect_validated_before_next_connection_and_no_cookie_forwarding(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        resp = conn.getresponse.return_value.__enter__.return_value
        resp.status = 302
        resp.getheader.return_value = "https://127.0.0.1/"
        with patch.object(network, "connect", return_value=conn) as opened, self.assertRaises(Problem):
            network.page("https://v.douyin.com/abc/", DY, headers={"cookie": "ignored", "authorization": "ignored"})
        self.assertEqual(opened.call_count, 1)
        self.assertFalse({"cookie", "authorization"} & conn.request.call_args.args[3].keys())


class ProviderTests(unittest.TestCase):
    def test_actual_ytdlp_extractor_against_local_page_fixture(self):
        # Feed public page structure to the installed extractor, not its normalized result.
        item = {"can_download": True, "title": "Sample", "user": {"username": "self"}, "video_duration": 2,
                "video_versions": [{"url": "https://s.cdninstagram.com/movie.mp4", "width": 160, "height": 90}]}
        data = {"xig_polaris_media": {"if_not_gated_logged_out": item}}
        relay = ["RelayPrefetchedStreamCache", 0, 0, [{"__bbox": {"result": {"data": data}}}]]
        tree = {"require": [["ScheduledServerJS", 0, 0, [{"__bbox": {"require": [relay]}}]]]}

        def offline(url, *_args, **_kwargs):
            if url.endswith("/p/ABCD"):
                body = "<script data-sjs>" + json.dumps(tree) + "</script>"
            elif "get_ruling" in url:
                body = "{}"
            else:
                body = '<script id="__eqmc">{"l":"fixture"}</script>'
            return url, {}, body.encode()

        with patch.object(providers, "page", offline):
            result = providers.instagram("https://www.instagram.com/p/ABCD/")
            meta, addresses = providers.choices(IG, result)
            self.assertEqual(meta["author"], "self")
            self.assertEqual(meta["formats"][0]["label"], "160 × 90")
            self.assertNotIn("cdninstagram", str(meta))
            self.assertEqual(addresses["160x90"], ["https://s.cdninstagram.com/movie.mp4"])
            item.pop("can_download")
            with self.assertRaises(Problem) as unconfirmed:
                providers.instagram("https://www.instagram.com/p/ABCD/")
            self.assertEqual(unconfirmed.exception.preview, {"title": "Sample", "author": "self", "duration": 2})
            item["user"]["is_private"] = True
            with self.assertRaises(Problem) as restricted:
                providers.instagram("https://www.instagram.com/p/ABCD/", licensed=True)
            self.assertIsNone(restricted.exception.preview)

    def test_instagram_keeps_allowed_audio_when_best_track_is_unusable(self):
        info = {"formats": [
            dict(url="https://s.cdninstagram.com/video", acodec="none", width=1280, height=720),
            dict(url="https://media.example.org/invalid", vcodec="none", abr=192),
            dict(url="https://s.cdninstagram.com/audio", vcodec="none", abr=96),
        ]}
        with patch("yt_dlp.extractor.instagram.InstagramIE.extract", return_value=info):
            data = providers.instagram("https://www.instagram.com/reel/ABCD/", licensed=True)
        self.assertEqual(providers.choices(IG, data)[1]["1280x720"],
                         ["https://s.cdninstagram.com/video", "https://s.cdninstagram.com/audio"])

    def test_douyin_embedded_public_item_matches_id_and_preserves_original_address(self):
        url = "https://a.douyinvod.com/playwm/?item=12345"
        item = {"aweme_id": "12345", "desc": "作品", "author": {"nickname": "作者"},
                "video": {"duration": 2200, "download_addr": {"url_list": [url]}}}
        router = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [item]}}}}
        body = ("<script>window._ROUTER_DATA = " + json.dumps(router) + ";</script>").encode()
        with patch.object(providers, "page", return_value=("https://www.iesdouyin.com/share/video/12345/", {}, body)):
            data = providers.douyin("https://v.douyin.com/abc")
        self.assertEqual(data["variants"][0][0]["url"], url)
        self.assertEqual(data["duration"], 2.2)
        with self.assertRaises(Problem):
            providers.douyin_item(body, "99999")

    def test_no_download_permission_no_drm_or_private_material(self):
        addr = {"url_list": ["https://media.douyinvod.com/a.mp4"]}
        video = {"play_addr": addr}
        with self.assertRaises(Problem):
            providers.douyin_public({"video": video})
        with self.assertRaises(Problem):
            providers.douyin_public({"video": video}, licensed="true")
        own = providers.douyin_public({"video": video}, licensed=True)
        self.assertEqual(own["variants"][0][0]["url"], addr["url_list"][0])
        video["download_addr"] = addr
        for guard in ({"is_private": True}, {"status": {"allow_download": False}},
                      {"video_control": {"prevent_download": True}}, {"is_pay": 1}, {"is_drm": True}):
            with self.subTest(guard=guard), self.assertRaises(Problem):
                providers.douyin_public({"video": video, **guard}, licensed=True)

    def test_douyin_preview_only_for_public_posts_with_missing_permission(self):
        item = {"desc": "公开标题", "author": {"nickname": "测试作者"},
                "video": {"play_addr": {"url_list": ["https://s.douyinvod.com/play?temp=123"]},
                          "duration": 3210}}
        with self.assertRaises(Problem) as pending:
            providers.douyin_public(item)
        self.assertEqual(pending.exception.code, "LICENSE")
        self.assertEqual(pending.exception.preview, {"title": "公开标题", "author": "测试作者", "duration": 3.21})
        for flag in ("is_private", "is_paid", "prevent_download"):
            with self.assertRaises(Problem) as denied:
                providers.douyin_public({**item, flag: True})
            self.assertIsNone(denied.exception.preview)

    def test_private_formats_order_audio_sizes_unapproved_cdn_rejected(self):
        big = dict(url="https://a.fbcdn.net/v", width=1280, height=720, filesize=32)
        audio = dict(url="https://a.fbcdn.net/a", filesize=2)
        low = dict(url="https://a.fbcdn.net/l", width=640, height=360)
        bad = dict(url="http://localhost/movie", height=4096)
        meta, addresses = providers.choices(IG, {"variants": [(low, None), (big, audio), (bad, None)]})
        self.assertEqual(meta["formatId"], "1280x720")
        self.assertEqual(meta["formats"][0]["size"], 34)
        self.assertEqual(len(addresses), 2)
        self.assertEqual(len(addresses["1280x720"]), 2)


if __name__ == "__main__":
    unittest.main()
