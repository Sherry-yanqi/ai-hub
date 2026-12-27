import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reader_batch_preflight.py"
SUBJECT = "[Jarvis-Reader-v2.1]"


class ReaderPreflightTests(unittest.TestCase):
    def setUp(self):
        self.batch = {
            "as_of": "2026-12-22T00:00:00Z",
            "batch_id": "sync-20261222-0000-v2",
            "ai_feed": [{"id": "a", "category": "商业模式", "date": "2026-12-22"}],
            "research": [{"id": "r", "date": "2026-12-22", "title": "样例",
                          "fact": "数据", "meaning": "分析", "condition": "增长",
                          "source": "https://example.org", "companies": []}],
            "items": [{"id": "i", "source": "https://example.org"}],
            "highlights": ["i", {"id": "r"}],
        }

    def check_cli(self, code, *extra, subject=SUBJECT, raw=None):
        with tempfile.TemporaryDirectory(dir=SCRIPT.parents[1]) as folder:
            path = Path(folder) / "batch.json"
            path.write_text(json.dumps(self.batch) if raw is None else raw, encoding="utf8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path), "--subject", subject, *extra],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertIn("FAIL" if code else "PASS", result.stdout)
        return result.stdout

    def test_valid(self):
        self.assertEqual(self.check_cli(0).strip(), "PASS sync-20261222-0000-v2")

    def test_suffix(self):
        self.assertIn("subject", self.check_cli(1, subject=SUBJECT + " "))

    def test_invalid_json(self):
        for raw in ("{", "[]"):
            self.assertIn("JSON", self.check_cli(1, raw=raw))

    def test_nonstandard_json_constant(self):
        self.batch["value"] = float("nan")
        self.assertIn("JSON", self.check_cli(1))

    def test_metadata(self):
        self.batch["batch_id"] = "sync-20261222-000"
        for stamp in ("2026-02-30T00:00:00Z", "2026-12-22T00:00:00+08:00",
                      "2026-12-22T00:00:00"):
            self.batch["as_of"] = stamp
            out = self.check_cli(1)
            for marker in ("as_of", "batch_id", "错误数 2"):
                self.assertIn(marker, out)

    def test_extend(self):
        self.batch["ai_feed"].append({"category": "工具"})
        self.assertIn("category", self.check_cli(1))
        self.check_cli(0, "--allow-category", "工具")

    def test_banned_even_with_override(self):
        self.batch["ai_feed"][0]["category"] = "商机"
        self.assertIn("商业模式", self.check_cli(1, "--allow-category", "商机"))

    def test_future_dates(self):
        self.batch["as_of"] = "2026-12-22T23:59:59.99+00:00"
        for section in ("ai_feed", "research", "items"):
            self.batch[section][0]["date"] = "2026-12-23"
        self.assertIn("错误数 3", self.check_cli(1))

    def test_research(self):
        self.batch["research"][0].update(condition="  ", companies="x")
        out = self.check_cli(1)
        self.assertIn("condition", out)
        self.assertIn("companies", out)

    def test_missing_and_null_ids(self):
        self.batch["items"].extend([{}, {}, {"id": None}, {"id": None}])
        self.check_cli(0)

    def test_duplicate_across_sections(self):
        self.batch["items"].append({"id": "a"})
        self.assertIn("id 重复", self.check_cli(1))

    def test_warnings(self):
        self.batch["items"][0]["source"] = "local"
        out = self.check_cli(0)
        self.assertEqual(out.count("WARN"), 1)
        self.assertIn("source", out)

    def test_dangling(self):
        for ref in ("missing", {"id": "missing"}, {}, []):
            self.batch["highlights"] = [ref]
            self.assertIn("FAIL highlights", self.check_cli(1))

    def test_daily(self):
        self.batch["batch_id"] = "ai-daily-20261222-1210.extra"
        for category in ("系统优化", "内容选题"):
            self.batch["ai_feed"][0]["category"] = category
            self.check_cli(0)

    def test_closed_schema(self):
        row = self.batch["research"][0]
        self.batch["highlights"] = []
        for field in list(row):
            value = row.pop(field)
            self.assertIn("research[0]." + field, self.check_cli(1))
            row[field] = value
        row["extra"] = None
        self.assertIn("非法字段", self.check_cli(1))

    def test_research_verification_and_composite_optional_fields_pass(self):
        row = self.batch["research"][0]
        row.update({
            "verification_status": "已证实",
            "evidence_links": [
                "https://www.cninfo.com.cn/new/disclosure/detail?id=100",
                {"url": "https://www.hkexnews.hk/listedco/listconews/sehk/2026/1222/test.pdf", "label": "港交所公告"},
            ],
            "verified_items": ["官方年报确认订单同比增长 28%"],
            "unverified_items": ["渠道口述明年排产翻倍尚未签单"],
            "verification_metric": "季报订单同比增速",
            "verification_date": "2027-01-15",
            "falsification_line": "订单增速跌破 10%",
            "falsifies_id": "old-research-001",
            "source_accuracy": {"rate": 75.5, "correct": 3, "total": 4, "note": "仅作只读展示"},
            "verified_at": "2026-12-22",
            "valid_until": "2027-01-22",
            "source_tier": "一手公告",
            "published_at": "2026-12-22",
            "original_date": "2026-12-22",
            "verified": True,
            "change_type": "结论变更",
            "active_conclusion": "官方公告已证实订单加速，维持跟踪",
            "conflict_resolution": "以交易所公告口径为准，旧估算口径折叠为脚注",
            "trigger_price": 42.5,
            "invalidation_line": "若订单增速低于 10% 则观点失效",
            "next_check_date": "2026-12-29",
            "conclusion_history": [
                {
                    "date": "2026-12-21",
                    "previous": "等待公告核验",
                    "conclusion": "维持观察",
                    "reason": "尚缺一手数据",
                    "source": "https://example.org/prev",
                }
            ],
            "topic_key": "order_growth_chain",
            "metric_key": "q4_order_yoy",
            "superseded_by": "r-newer-002",
            "footnotes": [
                "补充说明：原始口径无复权调整",
                {
                    "id": "fn-1",
                    "date": "2026-12-22",
                    "label": "估算口径",
                    "note": "盘中估算值已被官方披露口径取代",
                    "source": "https://example.org/est",
                    "status": "已被取代",
                },
            ],
        })
        self.check_cli(0)

        # Cover all five verification status tiers (Chinese + English) and scalar/null variants.
        for status in (
            "已证实", "部分证实", "待验证", "不可验证", "已证伪",
            "verified", "partially_verified", "pending_verification", "unverifiable", "falsified",
        ):
            row["verification_status"] = status
            row["verified_items"] = "单条已证实项"
            row["unverified_items"] = "单条未证实项"
            row["source_accuracy"] = 80
            row["trigger_price"] = "40-43 元"
            row["change_type"] = None
            self.check_cli(0)

        row["source_accuracy"] = "历史样本不足"
        self.check_cli(0)

    def test_research_early_signal_three_gates_fields_pass(self):
        row = self.batch["research"][0]
        row["early_signal"] = {
            "source_research_type": "产业链一手访谈转述",
            "core_claim": "核心客户 Q1 排产环比提升 20%",
            "price_valuation_position": "股价回落至近 3 年低位区间",
            "independent_corroboration": "上游设备商同期出货量回暖",
            "verification_metric": "一季报营收增速与存货周转",
            "verification_date": "2027-01-31",
            "falsification_condition": "一季报营收环比下滑或大客户砍单",
            "action_tier": "可以小仓试",
            "trial_cap": "总仓位不超过 2%",
            "trial_deadline": "2027-02-15",
            "trial_falsification_line": "跌破阶段低点或排产证伪即止损",
            "fundamental_floor": "账面现金充足且主业经营现金流为正",
            "source_accuracy": {"rate": "60%", "correct": 3, "total": 5},
        }
        for tier in (
            "只观察", "可以小仓试", "等证实再加",
            "observe_only", "small_trial", "wait_for_verification",
        ):
            row["early_signal"]["action_tier"] = tier
            self.check_cli(0)

    def test_ai_feed_optional_fields_and_closed_schema(self):
        item = self.batch["ai_feed"][0]
        item.update({
            "title": "AI 工程落地进展",
            "summary": "开源框架发布确定性校验插件",
            "source": "https://example.org/ai",
            "verification_status": "已证实",
            "evidence_links": ["https://example.org/release"],
            "verified_items": ["发布日志确认支持 JSON 严格校验"],
            "source_tier": "一手公告",
            "published_at": "2026-12-22",
            "verified": True,
            "change_type": "新事实",
            "active_conclusion": "可直接复用该校验方案",
        })
        self.check_cli(0)

        item["early_signal"] = {"core_claim": "ai_feed 不允许 early_signal"}
        self.assertIn("ai_feed[0] 含非法字段", self.check_cli(1))
        del item["early_signal"]

        item["unexpected_key"] = "bad"
        self.assertIn("ai_feed[0] 含非法字段", self.check_cli(1))

    def test_required_legacy_fields_still_enforced_with_new_optional_fields(self):
        row = self.batch["research"][0]
        self.batch["highlights"] = []
        row.update({
            "verification_status": "已证实",
            "evidence_links": ["https://example.org/ev"],
            "verified_items": ["已核实核心订单"],
            "early_signal": {
                "source_research_type": "渠道调研",
                "core_claim": "出货回暖",
                "price_valuation_position": "低位",
                "action_tier": "只观察",
            },
        })
        self.check_cli(0)
        for required in ("id", "date", "title", "fact", "meaning", "condition", "source", "companies"):
            saved = row.pop(required)
            self.assertIn("research[0]." + required, self.check_cli(1))
            row[required] = saved

    def test_unknown_fields_fail_closed_top_level_and_nested(self):
        row = self.batch["research"][0]

        row["unknown_top_key"] = "inject"
        self.assertIn("research[0] 含非法字段", self.check_cli(1))
        del row["unknown_top_key"]

        row["early_signal"] = {"core_claim": "有效说法", "unknown_es_key": "inject"}
        self.assertIn("research[0].early_signal 含非法字段", self.check_cli(1))
        del row["early_signal"]

        row["evidence_links"] = [{"url": "https://example.org/ev", "extra": "x"}]
        self.assertIn("research[0].evidence_links[0] 含非法字段", self.check_cli(1))
        del row["evidence_links"]

        row["source_accuracy"] = {"rate": 50, "extra": "x"}
        self.assertIn("research[0].source_accuracy 含非法字段", self.check_cli(1))
        del row["source_accuracy"]

        row["conclusion_history"] = [{"date": "2026-12-22", "conclusion": "有效", "extra": "x"}]
        self.assertIn("research[0].conclusion_history[0] 含非法字段", self.check_cli(1))
        del row["conclusion_history"]

        row["footnotes"] = [{"note": "有效脚注", "extra": "x"}]
        self.assertIn("research[0].footnotes[0] 含非法字段", self.check_cli(1))

    def test_optional_field_validation_and_anti_injection_guards(self):
        base_row = dict(self.batch["research"][0])
        cases = [
            ({"verification_status": "半证实"}, "verification_status"),
            ({"early_signal": {"action_tier": "重仓梭哈"}}, "early_signal.action_tier"),
            ({"evidence_links": ["javascript:alert(1)"]}, "evidence_links[0]"),
            ({"evidence_links": ["https://example.org/a\nX-Inject: 1"]}, "evidence_links[0]"),
            ({"active_conclusion": "正常文本\n注入头"}, "active_conclusion"),
            ({"early_signal": {"core_claim": "带换行\r\n注入"}}, "early_signal.core_claim"),
            ({"source_tier": "未核实", "verified": True}, "verified"),
            ({"published_at": "2026-12-21", "original_date": "2026-12-22"}, "published_at"),
            ({"published_at": "2026-12-23"}, "published_at"),
            ({"verified_at": "2026-12-23"}, "verified_at"),
            ({"falsifies_id": "r"}, "falsifies_id"),
            ({"superseded_by": "r"}, "superseded_by"),
            ({"trigger_price": True}, "trigger_price"),
            ({"source_accuracy": True}, "source_accuracy"),
            ({"source_accuracy": {"rate": 80, "correct": 6, "total": 5}}, "source_accuracy.correct"),
        ]
        for patch, marker in cases:
            self.batch["research"][0] = dict(base_row, **patch)
            out = self.check_cli(1)
            self.assertIn(marker, out)
