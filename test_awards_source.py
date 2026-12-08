import unittest

from awards_source import profile_evidence
from collector import Page


class AwardsTests(unittest.TestCase):
    def make_profile(self, role, biography):
        page = Page()
        page.feed(f'''<h1>Анна Пример</h1><h2>Анна Пример</h2>
                  <p>Должность: {role} Компания: Студия Пример Страна: Россия</p>
                  <a href="https://studio.example.com/">studio.example.com</a>
                  <p>{biography}</p><footer>Онлайн-платформа</footer>''')
        return page

    def test_only_explicit_local_practice_qualifies(self):
        url = "https://addawards.ru/jury/999999/"
        page = self.make_profile("Дизайнер интерьера", "Руководит студией. Команда из Калининграда, проектирующая интерьеры.")
        record, hosts = profile_evidence(page, url)
        self.assertEqual((record["name"], record["city"]), ("Анна Пример", "Калининград"))
        self.assertEqual(hosts, {"studio.example.com"})

    def test_project_city_and_unrelated_occupation_are_leads_only(self):
        for role, bio in (
            ("Дизайнер интерьера", "Проекты в Калининграде и Пензе."),
            ("Предметный дизайнер", "Команда из Калининграда, проектирующая мебель."),
        ):
            with self.subTest(role=role):
                record, hosts = profile_evidence(self.make_profile(role, bio),
                                                 "https://addawards.ru/jury/999999/")
                self.assertIsNone(record)
                self.assertEqual(hosts, {"studio.example.com"})
