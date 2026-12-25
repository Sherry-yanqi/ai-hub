"""Bilibili extractor adjustments for the free-video clue sync."""

from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import ExtractorError


class BiliClueIE(BiliBiliIE, plugin_name="BiliClue"):
    def _download_json(self, url_or_request, *args, **kwargs):
        if isinstance(url_or_request, str):
            if url_or_request.startswith("//"):
                url_or_request = "https:" + url_or_request
            elif url_or_request.startswith("http://aisubtitle.hdslb.com/"):
                url_or_request = "https://" + url_or_request[len("http://"):]
        return super()._download_json(url_or_request, *args, **kwargs)

    def _search_json(self, start_pattern, string, name, *args, **kwargs):
        result = super()._search_json(start_pattern, string, name, *args, **kwargs)
        if name == "initial state" and result:
            video = result.get("videoData") or result.get("videoInfo") or {}
            rights = video.get("rights") or {}
            if (video.get("is_upower_exclusive") or rights.get("is_upower_exclusive")
                    or rights.get("ugc_pay") or rights.get("pay")):
                raise ExtractorError("BILI_CLUE_PAID_VIDEO", expected=True)
        return result
