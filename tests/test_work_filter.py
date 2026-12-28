"""儿童向过滤规则回归测试：避免“幼儿园/鸭宝宝”误伤非儿童作品。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main as A


def _work(title, plot, genres):
    return {"id": title, "title": title, "plot": plot, "genres": genres}


class KidsWorkFilterTest(unittest.TestCase):
    def setUp(self):
        self.filter_cfg = {"filter": {"min_rating": 0, "filter_kids": True, "filter_r18": True}}

    def _kept(self, works, cfg=None):
        return [w["title"] for w in A._apply_work_filter(works, cfg or self.filter_cfg)]

    def test_full_time_spin_off_not_childish_despite_kindergarten_plot(self):
        works = [_work(
            "全职高手·荣耀小剧场",
            "叶修和他的小伙伴们在入学第二天就遇上了运动会，小朋友以小组为单位进行训练。"
            "该动画通过幼儿园小朋友的游戏竞技活动，展现了竞技精神和团队合作。",
            ["泡面番", "国产", "中国", "网游", "2024", "WEB"],
        )]
        self.assertEqual(self._kept(works), ["全职高手·荣耀小剧场"])

    def test_other_kindergarten_mentions_not_false_positive(self):
        works = [
            _work("少年同盟 2", "从幼儿园开始的青梅竹马，热闹的五人组形成了校园生活。", ["治愈", "校园"]),
            _work("杀手奶爸", "两个杀手收养了4岁女孩，接送幼儿园的工作非常慌张。", ["动作", "剧情", "喜剧"]),
            _work("动物世界", "鸭宝宝跟着鸭妈妈在河边散步。", ["自然", "纪录片"]),
        ]
        self.assertEqual(self._kept(works), ["少年同盟 2", "杀手奶爸", "动物世界"])

    def test_confirmed_children_works_stay_hidden(self):
        works = [
            _work("孔子归来", "以当代少年儿童的家庭、学校生活及社会活动为主描写对象，培养青少年美好品德。",
                  ["中国", "恐怖", "猎奇", "穿越", "TV", "原创"]),
            _work("熊熊帮帮团 第3季", "帮帮团帮助鸭妈妈找到鸭宝宝，大家一起成长。",
                  ["中国", "子供向", "原创", "TV"]),
            _work("阿U学英语", "阿U在日常的家庭和幼儿生活中，通过英语学习认识世界，帮助孩子学习英语知识。",
                  ["中国"]),
        ]
        self.assertEqual(self._kept(works), [])

    def test_explicit_kodomo_genre_filtered_without_plot_keywords(self):
        works = [_work("纸箱战机", "少年驾驶机甲展开冒险。", ["纸箱战机", "TV", "子供向"])]
        self.assertEqual(self._kept(works), [])

    def test_filter_disabled_returns_all(self):
        works = [
            _work("孔子归来", "以当代少年儿童的家庭、学校生活为主描写对象。", ["TV"]),
            _work("全职高手·荣耀小剧场", "幼儿园小朋友的游戏竞技活动。", ["泡面番", "网游"]),
        ]
        cfg = {"filter": {"min_rating": 0, "filter_kids": False, "filter_r18": False}}
        self.assertEqual(self._kept(works, cfg), ["孔子归来", "全职高手·荣耀小剧场"])


if __name__ == "__main__":
    unittest.main()
