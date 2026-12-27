# -*- coding: utf-8 -*-
"""v6.9.0 回归测试：盐选写魂、长短错落、去量化不退化、旧作者自动让位、本地参考库与接力前 200 字切片。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core import paths
from core import prompt_relay as relay
from core import reference_corpus as corpus
from core import story_studio as studio
from core.story_length import resolve_studio_length_policy
from core.zhihu_format import format_zhihu_story


def _make_v69_clean_story():
    lead = (
        "我妈把我租回家的假男友拉进家族群。\n\n"
        "还让他改名叫「招财」，说这样吉利。\n\n"
        "他真改了。\n\n"
        "改完还发了个红包，备注写着「给阿姨买糖吃」。\n\n"
        "我妈当场认他做干儿子。\n\n"
        "直到他转头问我：「你妈让我今晚住你屋。」\n\n"
        "「你怎么说的？」\n\n"
        "「我说行。」"
    )
    beats = [
        "他提着一盒素点心站在门外，雨点打湿了肩头。",
        "「给阿姨带的，第一次上门不能空手。」",
        "我接过纸袋，手心一暖，嘴上却说不用这么客气。",
        "饭桌上我妈笑得合不拢嘴，一个劲给他往碗里夹菜。",
        "我暗地里在桌下踩他鞋尖，他面不改色反手给我添了勺热汤。",
        "「她加班晚了，我在楼下等过她好几回。」",
        "二姑端着茶盏追问买房存款，他却笑着把话题轻巧带回我身上。",
        "亲戚散后他靠在阳台吹风，耳朵红得藏不住。",
        "我递过去半个削好的苹果，问他这出戏怎么越演越像真的。",
        "他咬了一口，低声答说有些话本来就没照着剧本念。",
        "窗外鞭炮炸响，屋里暖灯亮堂堂的，我的心跳忽然漏了一拍。",
        "楼道灯忽明忽暗，他摊开掌心，里头躺着一枚朴素的银戒。",
    ]
    sections = []
    for sec in range(1, 6):
        sec_lines = [f"{beats[(sec * 3 + i) % len(beats)]}" for i in range(30)]
        sections.append(f"{sec}\n\n" + "\n\n".join(sec_lines))
    return lead + "\n\n" + "\n\n".join(sections)


class ShortBeatAndNonRegressionV69Test(unittest.TestCase):
    def test_single_pass_prompt_embeds_yanxuan_soul_and_dequant_nonregression(self):
        prompt = studio.build_web_single_pass_prompt(
            "有没有甜到爆的睡前小短文？",
            author_profile={"author": "通用", "signature": {"tone": "随题"}},
            recent_names=("许禾", "江屿"),
        )
        for needle in (
            "反常规引擎",
            "100–150 字",
            "每句独立成段（共 6–8 个短段）",
            "10–18 字",
            "立人设名场面",
            "自带弹幕的冷幽默",
            "长短错落",
            "15–20 字",
            "18–25 字",
            "我叫 XX",
            "文学去量化红线",
            "开篇前 220 字严格零具象数字",
            "第一条/第二条/第三条",
            "咬牙花了一笔钱",
            "分成 5 节",
            "4000–5200 字",
            "题材真味锚点（纯甜/甜宠）",
            "【出稿前最后核对】",
            "周砚",
            "沈砚",
            "许禾",
        ):
            self.assertIn(needle, prompt, needle)
        self.assertNotIn("<reference_opening_sample>", prompt)

    def test_genre_fidelity_separates_sweet_bl_comedy_gentle_ancient_and_suspense(self):
        self.assertIn("甜向双男主", studio._genre_craft_cue("有没有好看的甜的双男主小说？"))
        self.assertIn("纯甜/甜宠", studio._genre_craft_cue("有没有甜到爆的睡前小短文？"))
        self.assertIn("沙雕/反差喜剧", studio._genre_craft_cue("有没有什么主角沙雕还有点大病的搞笑文啊？"))
        self.assertIn("细水长流古言", studio._genre_craft_cue("有没有平平淡淡细水长流的古言小说？"))
        self.assertIn("现实心理悬疑", studio._genre_craft_cue("有没有超级有意思的悬疑小说？"))

    def test_reference_craft_cue_clamps_extreme_rhythm_and_includes_opening_and_p90(self):
        ultra_choppy_ref = "\n\n".join(["「别走。」", "他拉住我。", "我甩开手。"] * 25)
        cue = studio._reference_craft_cue(ultra_choppy_ref)
        self.assertIn("起手方式偏「对话起手」", cue)
        self.assertIn("首句约 10 字", cue)
        self.assertIn("段均约 18 字", cue)
        self.assertIn("句均约 15 字", cue)
        self.assertIn("铺垫中句可到 26 字", cue)
        self.assertIn("对话约占", cue)
        self.assertNotIn("他拉住我", cue)

        ultra_bloated_ref = "\n\n".join(
            ["那位清冷禁欲永远把领口扣到最顶端的死对头正穿着我们的红黑队服稳稳坐在首席工程师的位子上。"] * 25
        )
        cue_long = studio._reference_craft_cue(ultra_bloated_ref)
        self.assertIn("首句约 18 字", cue_long)
        self.assertIn("段均约 25 字", cue_long)
        self.assertIn("句均约 20 字", cue_long)
        self.assertIn("铺垫中句可到 34 字", cue_long)

    def test_optional_reference_excerpt_is_off_by_default_and_bounded_when_enabled(self):
        ref = (
            "我把自己挂上了二手平台，标价一块，备注写着会喘气不包邮。\n\n"
            "买家私信第一句问能不能退货。\n\n"
            "我说不能，但可以给你表演一个当场去世。\n\n"
            + "后面还有很长一段具体剧情和人物对话不应该完整泄露进提示词。" * 20
        )
        p_off = studio.build_web_single_pass_prompt("有没有搞笑文？", ref_answer=ref)
        self.assertNotIn("<reference_opening_sample>", p_off)
        self.assertNotIn("会喘气不包邮", p_off)

        p_on = studio.build_web_single_pass_prompt(
            "有没有搞笑文？", ref_answer=ref, include_ref_excerpt=True
        )
        self.assertIn("<reference_opening_sample>", p_on)
        self.assertIn("严禁借用其中任何人物名字", p_on)
        sample_body = p_on.split("<reference_opening_sample>\n", 1)[1].split("\n</reference_opening_sample>", 1)[0]
        self.assertLessEqual(len(sample_body), 202)
        self.assertIn("会喘气不包邮", sample_body)

    def test_legacy_author_profile_auto_retires_while_fresh_profile_still_renders(self):
        weiyu_legacy = {
            "author": "卫雨",
            "profiled_at": "2026-08-15 17:24:22",
            "signature": {
                "tone": "焦虑、锋利、复仇与救赎并存。恐怖处逼近身体惊悚，爱情线趋向‘伪甜蜜+真撕裂’。",
                "style": "靠具体细节与信息落差制造爽感或惊悚。对白利落。",
            },
        }
        self.assertTrue(studio.is_legacy_author_profile(weiyu_legacy))
        rendered = studio.render_studio_voice(weiyu_legacy)
        for poison in ("焦虑、锋利", "身体惊悚", "伪甜蜜+真撕裂", "制造爽感或惊悚"):
            self.assertNotIn(poison, rendered)
        self.assertIn("对白利落", rendered)

        # Studio 单发模式遇到旧版 2026-08 单作者签名，直接让位给赛道工艺，不注入旧作者微调
        prompt_legacy = studio.build_web_single_pass_prompt(
            "有没有甜到爆的睡前小短文？", author_profile=weiyu_legacy
        )
        self.assertNotIn("可选声口微调", prompt_legacy)

        # 新提炼或干净自定义签名仍可正常作为声口微调注入
        fresh_custom = {
            "author": "新锐作者",
            "profiled_at": "2026-12-27 12:00:00",
            "signature": {"voice_signature": "轻快京片子吐槽风，收尾干脆"},
        }
        self.assertFalse(studio.is_legacy_author_profile(fresh_custom))
        prompt_fresh = studio.build_web_single_pass_prompt(
            "有没有甜到爆的睡前小短文？", author_profile=fresh_custom
        )
        self.assertIn("轻快京片子吐槽风", prompt_fresh)

    def test_local_gate_catches_bloated_feed_long_sentences_and_resume_opening_without_false_positives(self):
        clean = _make_v69_clean_story()
        res_clean = studio.deterministic_studio_check(clean, "有没有甜到爆的睡前小短文？")
        self.assertFalse(res_clean["hard_issues"], res_clean["hard_issues"])
        self.assertFalse(res_clean["soft_issues"], res_clean["soft_issues"])
        self.assertEqual(res_clean["stats"]["opening_numeric_hits"], 0)
        self.assertFalse(res_clean["stats"]["sec1_resume_opening"])

        bloated_lead = (
            "刚入职深山无归疗养院那宿，顶楼那位斯文俊美的傅先生笑着撕开了自己的脸皮，露出一张裂到耳根、淌着黑血的鬼嘴，低声问我怕不怕。\n\n"
            "我借着应急灯的光仔细端详了半晌，面无表情地在巡检本上划了一道，顺口提醒他记得早点让食堂少放辣免得口角炎继续恶化。\n\n"
            "那张狰狞滴血的鬼脸连同满屋子蓄势待发的恶煞当场僵死在了半空，谁也没想到新来的夜班监理根本不怕这套吓唬人的老把戏。"
        )
        bloated_lines = [
            f"一屋子平日里拿扳手敲轮胎比谁都凶的硬汉技师此刻齐刷刷低下头，极其认真地研究起脚底下的地砖花纹和第{ch}块石板。"
            for ch in ("甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬", "癸", "子", "丑", "寅", "卯")
        ]
        bloated_body = "\n\n".join(
            f"{sec}\n\n"
            + ("我叫许禾，来这里当夜班总务兼护工之前，在工地上干了大半辈子的土木监理。\n\n" if sec == 1 else "")
            + "\n\n".join(bloated_lines)
            for sec in range(1, 6)
        )
        res_bad = studio.deterministic_studio_check(bloated_lead + "\n\n" + bloated_body, "有没有那种钝感力超绝的女主？")
        soft_joined = "；".join(res_bad["soft_issues"])
        self.assertIn("开篇首屏过肥", soft_joined)
        self.assertIn("全文长句与修饰泡沫过多", soft_joined)
        self.assertIn("我叫XX", soft_joined)

    def test_zhihu_formatter_tightened_wall_split_stays_idempotent(self):
        wall = (
            "我刚把钥匙插进锁孔，门里头忽然传来一声轻响。"
            "客厅没开灯，只有冰箱发出低低的嗡嗡声，桌角那只玻璃杯还冒着热气。"
            "我往后退了半步，反手摸到了门边那把雨伞。"
        )
        out = format_zhihu_story(wall)
        paras = out.split("\n\n")
        self.assertGreaterEqual(len(paras), 2, paras)
        self.assertEqual(format_zhihu_story(out), out)

    def test_studio_default_length_policy_is_golden_5_section_window(self):
        policy = resolve_studio_length_policy("有没有让人欲罢不能的甜宠故事？")
        self.assertEqual(policy["target"], (4000, 5200))
        self.assertEqual(policy["target_chapters"], 5)
        self.assertEqual((policy["floor"], policy["hard_floor"], policy["ceiling"]), (3000, 2600, 15000))


class ReferenceCorpusAndRelayToggleV69Test(unittest.TestCase):
    def test_reference_corpus_records_dedups_and_imports_yanxuan_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reference_corpus.sqlite3"
            body = "\n\n".join([f"这是一段节奏鲜活、带反转张力的知乎高赞故事测试段落，主角反手掀了桌子第{i}回。" for i in range(45)])

            # 低赞跳过
            skipped = corpus.record_zhihu_reference(
                "有没有好看的故事？", body, url="https://www.zhihu.com/question/12345",
                likes=5, db_path=db,
            )
            self.assertIsNone(skipped)

            # 达标入库 + 重复去重并保留更高赞数
            r1 = corpus.record_zhihu_reference(
                "有没有好看的故事？", body, url="https://www.zhihu.com/question/12345",
                likes=120, db_path=db,
            )
            self.assertTrue(r1["inserted"])
            r2 = corpus.record_zhihu_reference(
                "有没有好看的故事？", body, url="https://www.zhihu.com/question/12345",
                likes=350, db_path=db,
            )
            self.assertFalse(r2["inserted"])
            self.assertTrue(r2["deduplicated"])
            self.assertTrue(corpus.has_source("zhihu_top_answer", r1["source_key"], db_path=db))

            # 盐选本地研究稿导入：剥离元信息、跳过合成对照稿、二次导入全去重
            study_dir = Path(tmp) / "yanxuan"
            study_dir.mkdir()
            real_yx = study_dir / "示例盐选.private.txt"
            real_yx.write_text(
                "# 示例盐选\n作者: 伏城 | 赞同: 49479 | 评论: 228\n"
                "来源: https://www.zhihu.com/market/paid_column/111/section/222\n"
                "验证: auth=True\n\n"
                + "\n\n".join(["十三岁那年我进宫认亲，父皇问我想要什么。", "我说要两艘船跑路。"] * 60),
                encoding="utf-8",
            )
            (study_dir / "blind-A.private.txt").write_text("盲评草稿" * 500, encoding="utf-8")

            imp1 = corpus.import_yanxuan_study_files([study_dir], db_path=db)
            self.assertEqual(imp1["imported"], 1)
            self.assertEqual(imp1["skipped"], 1)
            self.assertTrue(corpus.has_source("yanxuan_member", "yanxuan:111:222", db_path=db))

            imp2 = corpus.import_yanxuan_study_files([study_dir], db_path=db)
            self.assertEqual(imp2["imported"], 0)
            self.assertEqual(imp2["deduplicated"], 1)

            stats = corpus.corpus_stats(db_path=db)
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["by_kind"]["yanxuan_member"], 1)
            self.assertEqual(stats["by_kind"]["zhihu_top_answer"], 1)
            rows = corpus.list_sources("yanxuan_member", db_path=db)
            self.assertEqual(rows[0]["author"], "伏城")
            self.assertEqual(rows[0]["likes"], 49479)
            self.assertGreater(rows[0]["rhythm"]["avg_sent"], 0)

    def test_relay_prompt_toggle_rebuilds_without_browser_and_archives_reference(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, "DATA_ROOT", tmp):
            from webui.server import app

            ref_text = (
                "我相亲相到一个职业差评师，专给恋爱脑打一星。\n\n"
                "他坐我对面掏出小本本问我有哪些缺点。\n\n"
                + "这是一段充实的高赞参考故事正文，包含对话与节奏变化。" * 50
            )

            class _FakeWf:
                author = ""
                last_topic_meta = {"q_ref_likes": 880, "q_topic_tier": "story", "q_topics": ["甜宠文"]}

            card = relay._new_card(
                _FakeWf(),
                "有没有甜到爆的睡前小短文？",
                ref_text,
                {"likes": 880},
                "https://www.zhihu.com/question/999888",
                "manual",
            )
            relay._insert(card)
            self.assertFalse(card["include_ref_excerpt"])
            self.assertNotIn("<reference_opening_sample>", card["prompt"])
            # 备料同时静默沉淀进了本地参考库
            self.assertEqual(corpus.corpus_stats()["by_kind"].get("zhihu_top_answer"), 1)

            # 通过 HTTP 接口即时切换前 200 字参考切片（零浏览器）
            client = TestClient(app)
            resp_on = client.post(
                f"/api/relay/tasks/{card['id']}/prompt",
                json={"include_ref_excerpt": True, "revision": 1},
            )
            self.assertEqual(resp_on.status_code, 200, resp_on.text)
            task_on = resp_on.json()["task"]
            self.assertTrue(task_on["include_ref_excerpt"])
            self.assertEqual(task_on["revision"], 2)
            self.assertIn("<reference_opening_sample>", task_on["prompt"])
            self.assertIn("职业差评师", task_on["prompt"])

            resp_off = client.post(
                f"/api/relay/tasks/{card['id']}/prompt",
                json={"include_ref_excerpt": False, "revision": 2},
            )
            self.assertEqual(resp_off.status_code, 200, resp_off.text)
            task_off = resp_off.json()["task"]
            self.assertFalse(task_off["include_ref_excerpt"])
            self.assertEqual(task_off["revision"], 3)
            self.assertNotIn("<reference_opening_sample>", task_off["prompt"])


class AvoidedThemeThreeLayerDefenseV691Test(unittest.TestCase):
    def test_layer1_topic_gate_hard_excludes_ghost_horror_funeral_even_with_novel_tag(self):
        from core import topic_selector

        # 鬼怪/灵异/规则怪谈/恐怖/丧葬即便同时带有「小说」「故事」也必须硬排除
        for topics in (
            ["小说", "鬼故事"],
            ["故事", "灵异故事"],
            ["网络小说", "规则怪谈"],
            ["短篇故事", "恐怖故事"],
            ["故事", "民俗故事"],
            ["小说", "丧葬"],
        ):
            info = topic_selector.classify_question_topics(topics, "测试题")
            self.assertEqual(info["tier"], "excluded", (topics, info))
            self.assertTrue(info["reason"].startswith("avoided_theme_tag:"), info)

        # 标题硬排除（即便标签只标了「小说」）
        for bad_title in (
            "有哪些让人听了毛骨悚然的鬼故事？",
            "有没有好看的灵异规则怪谈小说？",
            "有没有入殓师或殡仪馆题材的小说？",
        ):
            info = topic_selector.classify_question_topics(["小说"], bad_title)
            self.assertEqual(info["tier"], "excluded", (bad_title, info))
            self.assertEqual(info["reason"], "avoided_theme_title", info)

        # 正常悬疑、甜宠、病娇、言情「阴湿男鬼」以及「娱乐圈+小说」全部保留
        self.assertEqual(topic_selector.classify_question_topics(["悬疑小说"], "有没有超级有意思的悬疑小说？")["tier"], "story")
        self.assertEqual(topic_selector.classify_question_topics(["甜宠文"], "有什么甜文小说推荐？")["tier"], "story")
        self.assertEqual(topic_selector.classify_question_topics(["言情小说"], "有没有阴湿男鬼男主的甜文？")["tier"], "story")
        self.assertEqual(topic_selector.classify_question_topics(["娱乐圈", "小说"], "娱乐圈甜文")["tier"], "story")

    def test_layer2_prompts_have_zero_pink_elephants_and_fix_sweet_routing(self):
        # 修复「有什么甜文小说推荐？」漏匹配纯甜锚点
        self.assertIn("纯甜/甜宠", studio._genre_craft_cue("有什么甜文小说推荐？"))
        for title in (
            "有什么甜文小说推荐？",
            "有好看的短篇小说推荐吗？",
            "有没有什么主角沙雕还有点大病的搞笑文啊？",
            "有没有超级有意思的悬疑小说？",
            "有没有好看的甜的双男主小说？",
        ):
            p = studio.build_web_single_pass_prompt(title)
            self.assertIn("人间烟火与生命敬畏边界", p, title)
            for pink in ("殡仪馆", "遗体化妆", "凶宅", "鬼屋", "红嫁衣棺材", "冲喜", "人皮", "头皮发麻", "生死钩子"):
                self.assertNotIn(pink, p, (title, pink))

    def test_layer3_detector_blocks_funeral_bone_ash_and_ghost_without_hurting_detective_or_daily(self):
        from core.detectors import check_avoided_theme

        # 必拦：哭丧/白事、骨灰段子、入殓师、捞尸、鬼魂/人皮
        bad_cases = [
            "我相亲相到了一个哭丧专业户。他说他主业是替人哭灵，副业是给人送终。",
            "我把我爸的骨灰做成了烟花。别急着骂我不孝，这是他自己的主意。",
            "我把我爸的骨灰撒进了共享单车车筐，想让他到处跑。",
            "我们这行干入殓师有条规矩：遗体脸上的妆谁化的谁卸，殡仪馆里不能乱碰。",
            "后来我成了业内最缺德的捞尸人，守灵那晚棺材板突然动了。",
            "半夜醒来，我在床脚摸到一张凉滑滑的人皮，窗外飘过一道白衣女鬼。",
        ]
        for txt in bad_cases:
            res = check_avoided_theme(txt)
            self.assertTrue(res["flagged"], txt)

        # 必放行：正常现实悬疑（允许出现凶手/命案/尸体）、普通提及先人、言情「阴湿男鬼」
        safe_cases = [
            "刑警队接到报案，老城区巷口发现一具尸体，现场没有凶手指纹，案件疑点重重。我翻开卷宗开始逐一核查动机。",
            "我把我妈留给我的馄饨铺盘出去那天，签完字才想起外婆去世前画在账册上的那个圈。她走得急，只留下一句不许还。",
            "朋友说我相亲对象是典型阴湿男鬼款，背地里把我高中笔记全买回去珍藏，表面上却装得一本正经。",
        ]
        for txt in safe_cases:
            res = check_avoided_theme(txt)
            self.assertFalse(res["flagged"], (txt, res))

        # 端到端硬门禁：deterministic_studio_check 将越界稿标为 hard_issues 且修订提示含题材重写警报
        bad_story = "我相亲相到了一个哭丧专业户，他说主业替人哭灵，副业做白事送终。\n\n" + _make_v69_clean_story()
        chk = studio.deterministic_studio_check(bad_story, "有什么甜文小说推荐？")
        self.assertTrue(any(h.startswith("题材越界") for h in chk["hard_issues"]), chk["hard_issues"])
        rev_prompt = studio.build_web_same_session_revision_prompt("有什么甜文小说推荐？", chk["hard_issues"])
        self.assertIn("最高优先题材重写", rev_prompt)


if __name__ == "__main__":
    unittest.main()
