import unittest

from collector import SourceError, verify_content

URL = "https://portfolio.example/about"
PROFILE = "https://www.instagram.com/janesmith/"


class OwnershipTests(unittest.TestCase):
    def verify(self, html):
        return verify_content({"source_url": URL}, html, discover_profile=True, overture_person=True)

    def test_personal_heading_and_named_link(self):
        page = f'''
            <meta name="author" content="Jane Smith">
            <section><h1>Jane Smith</h1><p>Interior designer</p>
            <a href="{PROFILE}" aria-label="Jane Smith on Instagram">Instagram</a></section>
        '''
        self.assertEqual(self.verify(page)["instagram_url"], PROFILE)

    def test_person_microdata(self):
        page = f'''
            <article itemscope itemtype="https://schema.org/Person">
            <h1 itemprop="name">Jane Smith</h1>
            <p itemprop="jobTitle">Interior designer</p>
            <a href="{PROFILE}" itemprop="sameAs">Instagram</a></article>
        '''
        self.assertEqual(self.verify(page)["name"], "Jane Smith")

    def test_handle_match_without_local_ownership_is_insufficient(self):
        page = f'''
            <meta name="author" content="Jane Smith">
            <main><h1>Jane Smith</h1><p>Interior designer</p></main>
            <footer><a href="{PROFILE}">Instagram</a></footer>
        '''
        with self.assertRaisesRegex(SourceError, "person_not_confirmed"):
            self.verify(page)

    def test_organization_claim_conflicts_with_personal_link(self):
        page = f'''
            <script type="application/ld+json">
            {{"@type": "Organization", "sameAs": "{PROFILE}"}}
            </script>
            <section><h1>Jane Smith</h1><p>Interior designer</p>
            <a href="{PROFILE}">Jane Smith on Instagram</a></section>
        '''
        with self.assertRaisesRegex(SourceError, "person_not_confirmed"):
            self.verify(page)

    def test_team_with_two_attributions_requires_a_review(self):
        page = f'''
            <article><h2>Jane Smith</h2><p>Interior designer</p>
            <a href="{PROFILE}">Jane Smith on Instagram</a></article>
            <article><h2>Rita Perry</h2><p>Interior designer</p>
            <a href="https://www.instagram.com/ritaperry/">Rita Perry on Instagram</a></article>
        '''
        with self.assertRaisesRegex(SourceError, "person_not_confirmed"):
            self.verify(page)
