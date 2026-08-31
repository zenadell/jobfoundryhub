"""
Fetch real entry-level job listings from the Adzuna API
and save them into the local Job / Company / JobCategory tables.

Usage:
    python manage.py sync_adzuna_jobs
"""

import os
import random
import hashlib
import re
import time
import requests
from collections import deque
from datetime import timedelta
from urllib.parse import urlparse

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.text import slugify

from apps.jobs.models import Job, Company, JobCategory
from apps.jobs.utils import normalize_title
from apps.jobs.indexing import notify_google

# ── Adzuna credentials ──────────────────────────────────────────
ADZUNA_APP_ID = os.environ.get('ADZUNA_APP_ID', '')
ADZUNA_API_KEY = os.environ.get('ADZUNA_API_KEY', '')
# Only fetch postings from the last N days (keeps the feed fresh).
ADZUNA_MAX_DAYS_OLD = int(os.environ.get('ADZUNA_MAX_DAYS_OLD', '3'))

# ── Gemini (Google AI) config ───────────────────────────────────
GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-3.1-flash-lite')
GEMINI_ENDPOINT = (
    'https://generativelanguage.googleapis.com/v1beta/models/'
    f'{GEMINI_MODEL}:generateContent'
)
# Free-tier requests-per-minute per key for flash-lite. We keep 1 in reserve.
GEMINI_RPM_PER_KEY = int(os.environ.get('GEMINI_RPM_PER_KEY', '15'))

# ── Countries & currency mapping ────────────────────────────────
COUNTRIES = {
    'us': {'currency': 'USD', 'country_name': 'United States'},
    'gb': {'currency': 'GBP', 'country_name': 'United Kingdom'},
}

# ── Search queries for variety ──────────────────────────────────
SEARCH_QUERIES = {
    'us': [
        'software engineer junior',
        'marketing coordinator',
        'data analyst',
        'financial analyst entry level',
        'product manager associate',
        'UX designer junior',
        'hr coordinator',
    ],
    'gb': [
        'graduate scheme',
        'graduate trainee',
        'junior developer',
        'marketing graduate',
        # Also keep some curated company names for GB to maintain quality
        'Hays', 'Bupa', 'Tesco', 'Deliveroo', 'Barclays', 'Vodafone', 'Sky', 'Sainsbury'
    ],
}

# ── Remote-focused queries (jobs flagged is_remote=True) ────────
# Spread across the categories shown in the "Remote Jobs" footer so
# those landing pages actually fill up. Searched on US (largest remote
# market). Run every day (1 page) and in bulk via `--remote`.
REMOTE_QUERIES = [
    'remote software developer',
    'remote software engineer',
    'remote frontend developer',
    'remote backend developer',
    'remote full stack developer',
    'remote data analyst',
    'remote data engineer',
    'remote data scientist',
    'remote marketing',
    'remote digital marketing',
    'remote social media',
    'remote content writer',
    'remote copywriter',
    'remote sales representative',
    'remote account executive',
    'remote business development',
    'remote customer service',
    'remote customer support',
    'remote financial analyst',
    'remote accountant',
    'remote bookkeeper',
    'remote project manager',
    'remote product manager',
    'remote ux designer',
    'remote graphic designer',
    'remote recruiter',
    'remote virtual assistant',
    'remote it support',
]

# ── Category mapping (keyword → category name) ─────────────────
CATEGORY_MAP = [
    (['market', 'social media', 'seo', 'content'],       'Marketing'),
    (['develop', 'engineer', 'software', 'program', 'devops', 'frontend', 'backend'], 'Technology'),
    (['design', 'creative', 'graphic', 'ux', 'ui'],      'Design'),
    (['data', 'analyst', 'analytics', 'scientist'],       'Data & Analytics'),
    (['finance', 'account', 'audit', 'tax', 'banking'],   'Finance'),
    (['hr', 'human resource', 'recruit', 'talent'],       'Human Resources'),
    (['customer', 'support', 'service', 'help desk'],     'Customer Service'),
    (['sales', 'business develop'],                        'Sales'),
]

# ── Category Details (Requirements & Expanded Descriptions) ────
CATEGORY_DETAILS = {
    'Marketing': {
        'requirements': [
            "Experience with digital marketing tools and social media platforms.",
            "Strong copywriting skills and ability to create engaging content.",
            "Analytical mindset with familiarity in SEO/SEM best practices.",
            "Excellent communication and collaborative team-work skills.",
            "Degree in Marketing, Communications, or a related field preferred.",
            "Proficiency in Google Analytics and basic design tools like Canva."
        ],
        'extra_desc': "Joining our marketing team means you'll be at the forefront of our brand's growth. You will collaborate with cross-functional teams to design, implement, and track performance-driven campaigns that resonate with our global audience. We value creativity, data-backed decision-making, and a passion for storytelling."
    },
    'Technology': {
        'requirements': [
            "Proficiency in at least one modern programming language (Python, JS, Java, etc.).",
            "Understanding of software development life cycles and version control (Git).",
            "Strong problem-solving skills and attention to technical detail.",
            "Familiarity with cloud platforms (AWS, Azure, or Google Cloud) is a plus.",
            "Ability to work in an agile, fast-paced environment.",
            "Degree in Computer Science or equivalent practical experience."
        ],
        'extra_desc': "Our engineering team is dedicated to building robust, scalable solutions that solve real-world problems. You will work alongside senior developers to architect and deploy high-quality code. We emphasize continuous learning, peer code reviews, and staying ahead of the curve with emerging technologies."
    },
    'Design': {
        'requirements': [
            "Strong portfolio demonstrating proficiency in UI/UX or Graphic Design.",
            "Mastery of design tools such as Figma, Adobe Creative Suite, or Sketch.",
            "Deep understanding of typography, color theory, and layout principles.",
            "Ability to translate complex user needs into intuitive design solutions.",
            "Excellent presentation and communication skills to explain design choices.",
            "Degree in Design, Fine Arts, or a related field is highly valued."
        ],
        'extra_desc': "Design is at the heart of our user experience. You will be responsible for creating visually stunning and highly functional interfaces. We are looking for designers who are passionate about user-centric design and aren't afraid to push creative boundaries."
    },
    'Data & Analytics': {
        'requirements': [
            "Strong proficiency in SQL and data visualization tools (Tableau, PowerBI).",
            "Experience with statistical programming languages like R or Python.",
            "Ability to derive actionable insights from large, complex datasets.",
            "Strong mathematical background and analytical thinking.",
            "Experience with data warehousing and ETL processes is beneficial.",
            "Degree in Statistics, Mathematics, Economics, or a related field."
        ],
        'extra_desc': "Data drives every decision we make. As a member of our analytics team, you will help us unlock the value hidden in our data. You'll build models, create dashboards, and present findings that directly influence our strategic roadmap."
    },
    'Finance': {
        'requirements': [
            "Strong understanding of accounting principles and financial reporting.",
            "Proficiency in MS Excel (advanced formulas, pivot tables, modeling).",
            "High level of accuracy and attention to detail in financial calculations.",
            "Ability to manage multiple deadlines in a fast-paced environment.",
            "Strong ethical standards and understanding of regulatory compliance.",
            "Degree in Finance, Accounting, or Economics; progress toward CPA/CFA is a plus."
        ],
        'extra_desc': "Our finance team ensures the fiscal health and stability of our operations. You will support budgeting, forecasting, and financial analysis to help the company grow sustainably. We value integrity, precision, and the ability to turn numbers into strategic advice."
    },
    'Human Resources': {
        'requirements': [
            "Strong interpersonal skills and ability to manage sensitive information.",
            "Familiarity with employment laws and HR best practices.",
            "Experience with recruitment processes and applicant tracking systems.",
            "Excellent organizational and time-management skills.",
            "Ability to foster a positive and inclusive workplace culture.",
            "Degree in Human Resources, Business, or Psychology preferred."
        ],
        'extra_desc': "People are our most important asset. In this role, you will help us attract, develop, and retain the best talent. You'll be a key part of our culture-building initiatives and ensure that every employee feels supported and valued."
    },
    'Customer Service': {
        'requirements': [
            "Excellent verbal and written communication skills.",
            "Empathy and patience when dealing with complex customer inquiries.",
            "Ability to handle high-pressure situations with a professional attitude.",
            "Strong problem-solving skills and ability to think on your feet.",
            "Proficiency in CRM software and helpdesk tools (Zendesk, Salesforce).",
            "Previous experience in a customer-facing role is highly desirable."
        ],
        'extra_desc': "Our customer service team is the face of our company. You will be the first point of contact for our users, ensuring they have a seamless and positive experience. We are looking for people who are passionate about helping others and solving problems."
    },
    'Sales': {
        'requirements': [
            "Proven track record of meeting or exceeding sales targets.",
            "Strong negotiation skills and ability to close deals effectively.",
            "Excellent relationship-building and networking abilities.",
            "Self-motivated with a high level of resilience and drive.",
            "Strong understanding of the sales funnel and CRM management.",
            "Degree in Business or Marketing is preferred but not mandatory."
        ],
        'extra_desc': "Our sales team is responsible for driving revenue and expanding our market reach. You will identify new opportunities, build lasting partnerships, and represent our products to key stakeholders. We value ambition, persistence, and a results-oriented mindset."
    },
}

# ── Well-known company → domain mapping for logo fetching ──────
KNOWN_DOMAINS = {
    'hays': 'hays.co.uk',
    'bupa': 'bupa.co.uk',
    'tesco': 'tesco.com',
    'deliveroo': 'deliveroo.co.uk',
    'barclays': 'barclays.co.uk',
    'vodafone': 'vodafone.co.uk',
    'sky': 'sky.com',
    'sainsbury': 'sainsburys.co.uk',
    'o2': 'o2.co.uk',
    'ee': 'ee.co.uk',
}


class _GeminiRateLimiter:
    """
    Sliding-window limiter across one or more Gemini keys.

    Allows ``(rpm_per_key - 1) * num_keys`` calls per rolling 60s window and
    round-robins the keys. When the window is full it sleeps just long enough
    for the oldest call to age out, logs the rest, and then continues — so a
    long sync paces itself and never trips the quota.
    """

    def __init__(self, keys, rpm_per_key, logger):
        self.keys = list(keys)
        # Keep 1 request/min in reserve per key for safety.
        self.limit = max(1, (rpm_per_key - 1) * max(1, len(self.keys)))
        self.window = deque()        # timestamps of recent calls
        self._idx = 0
        self._log = logger

    def next_key(self):
        key = self.keys[self._idx % len(self.keys)]
        self._idx += 1
        return key

    def acquire(self):
        """Block until a call is allowed under the rolling-minute budget."""
        now = time.time()
        while self.window and now - self.window[0] >= 60:
            self.window.popleft()

        if len(self.window) >= self.limit:
            wait = 60 - (now - self.window[0]) + 0.2
            if wait > 0:
                self._log(
                    f"Hit Gemini budget ({self.limit}/min across {len(self.keys)} key(s)). "
                    f"Resting {wait:.0f}s, then continuing..."
                )
                time.sleep(wait)
            now = time.time()
            while self.window and now - self.window[0] >= 60:
                self.window.popleft()

        self.window.append(time.time())


class Command(BaseCommand):
    help = 'Fetch entry-level jobs from Adzuna API and save to database'

    def add_arguments(self, parser):
        parser.add_argument(
            '--delete-dummy',
            action='store_true',
            help='Delete old seed/dummy jobs before syncing',
        )
        parser.add_argument(
            '--remote',
            action='store_true',
            help='Bulk-pull REMOTE jobs only (uses REMOTE_QUERIES across several pages).',
        )
        parser.add_argument(
            '--pages',
            type=int,
            default=3,
            help='Pages to fetch per query in --remote mode (default 3, ~50 jobs/page).',
        )
        parser.add_argument(
            '--max-days-old',
            type=int,
            default=None,
            help='Override the recency window (days). Useful for a wider one-off backfill.',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ai_enabled = False
        self.ai_keys = []
        self.limiter = None
        # Run-summary counters
        self.ai_ok = 0
        self.ai_fallback = 0

    def _load_ai_config(self):
        """
        Resolve Gemini keys + on/off switch. SiteSettings (admin-editable)
        wins; falls back to the GEMINI_API_KEYS env var (newline or comma
        separated).
        """
        enabled = True
        raw_keys = ''
        try:
            from apps.core.models import SiteSettings
            s = SiteSettings.get()
            enabled = s.ai_rewrite_enabled
            raw_keys = s.gemini_api_keys or ''
        except Exception:
            pass

        if not raw_keys.strip():
            raw_keys = os.environ.get('GEMINI_API_KEYS', '') or os.environ.get('GEMINI_API_KEY', '')

        keys = [k.strip() for k in re.split(r'[\n,]+', raw_keys) if k.strip()]

        self.ai_keys = keys
        self.ai_enabled = bool(enabled and keys)
        if self.ai_enabled:
            self.limiter = _GeminiRateLimiter(
                keys, GEMINI_RPM_PER_KEY,
                logger=lambda m: self.stdout.write(self.style.WARNING(f'  ⏳ {m}')),
            )
            budget = (GEMINI_RPM_PER_KEY - 1) * len(keys)
            self.stdout.write(self.style.SUCCESS(
                f'🤖 Gemini rewriting ON — model={GEMINI_MODEL}, '
                f'{len(keys)} key(s), ~{budget} rewrites/min before a short rest.'
            ))
        else:
            self.stdout.write(self.style.WARNING(
                '🤖 Gemini rewriting OFF (no keys or disabled) — using template descriptions.'
            ))

    def handle(self, *args, **options):
        if not ADZUNA_APP_ID or not ADZUNA_API_KEY:
            raise CommandError(
                "ADZUNA_APP_ID and ADZUNA_API_KEY must be set in the environment. "
                "Get credentials at https://developer.adzuna.com/ and add them to "
                "your .env file locally, or to the Render dashboard in production."
            )

        self.stdout.write("Starting Adzuna sync...")

        self._load_ai_config()

        max_days_old = options.get('max_days_old')
        total_saved = 0

        if options.get('remote'):
            # ── Bulk remote pull: REMOTE_QUERIES across several pages ──
            pages = max(1, options.get('pages') or 3)
            self.stdout.write(self.style.MIGRATE_HEADING(
                f"\n🏠 Bulk REMOTE pull — {len(REMOTE_QUERIES)} queries × {pages} page(s)..."
            ))
            for query in REMOTE_QUERIES:
                for page in range(1, pages + 1):
                    count = self._fetch_and_save(
                        query, 'us', page=page, force_remote=True,
                        max_days_old=max_days_old,
                    )
                    total_saved += count
                    time.sleep(0.5)
                    if count == 0 and page > 1:
                        break  # no more results for this query
        else:
            # ── Normal daily sync: entry-level queries + fresh remote ──
            for country_code, queries in SEARCH_QUERIES.items():
                self.stdout.write(self.style.MIGRATE_HEADING(f"\n🌍 Syncing {COUNTRIES[country_code]['country_name']} ({country_code.upper()})..."))
                for query in queries:
                    count = self._fetch_and_save(query, country_code, max_days_old=max_days_old)
                    total_saved += count
                    time.sleep(0.5)

            # Keep the "Remote Jobs" pages fresh every run (1 page each).
            self.stdout.write(self.style.MIGRATE_HEADING("\n🏠 Syncing fresh REMOTE jobs (US)..."))
            for query in REMOTE_QUERIES:
                count = self._fetch_and_save(query, 'us', force_remote=True, max_days_old=max_days_old)
                total_saved += count
                time.sleep(0.5)

        self.stdout.write(self.style.SUCCESS(
            f'\n✅ Total jobs synced: {total_saved}'
        ))
        if self.ai_enabled:
            self.stdout.write(self.style.SUCCESS(
                f'   ✍️  AI rewrites: {self.ai_ok} succeeded, '
                f'{self.ai_fallback} fell back to template.'
            ))

    # ─────────────────────────────────────────────────────────────
    #  FETCH ONE SEARCH PAGE
    # ─────────────────────────────────────────────────────────────
    def _fetch_and_save(self, query, country_code, page=1, force_remote=False, max_days_old=None):
        """Fetch one page of results from Adzuna and save them."""
        url = f'https://api.adzuna.com/v1/api/jobs/{country_code}/search/{page}'
        meta = COUNTRIES[country_code]

        params = {
            'app_id': ADZUNA_APP_ID,
            'app_key': ADZUNA_API_KEY,
            'results_per_page': 50 if force_remote else 20,
            'what': query,
            # Pull the NEWEST postings within a recent window so each run
            # brings genuinely fresh jobs instead of re-fetching the same
            # relevance-ranked top results (which just get deduped away).
            'sort_by': 'date',
            'max_days_old': max_days_old if max_days_old is not None else ADZUNA_MAX_DAYS_OLD,
            'content-type': 'application/json',
        }

        try:
            self.stdout.write(f'  📡 Fetching: "{query}" in {country_code.upper()} (page {page})...')
            resp = requests.get(url, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as e:
            self.stderr.write(self.style.WARNING(
                f'  ⚠️  API error for "{query}": {e}'
            ))
            return 0

        results = data.get('results', [])
        saved = 0

        for item in results:
            try:
                if self._save_job(item, country_code, meta, force_remote=force_remote):
                    saved += 1
            except Exception as e:
                self.stderr.write(self.style.WARNING(
                    f'  ⚠️  Skipped job: {e}'
                ))

        self.stdout.write(f'     → Saved {saved}/{len(results)} jobs')
        return saved

    # ─────────────────────────────────────────────────────────────
    #  SAVE ONE JOB
    # ─────────────────────────────────────────────────────────────
    def _save_job(self, item, country_code, meta, force_remote=False):
        """Parse one Adzuna result dict and save as a Job."""
        title = (item.get('title') or '').strip()
        if not title:
            return False

        # Clean HTML tags from title
        title = re.sub(r'<[^>]+>', '', title).strip()
        if not title:
            return False

        # ── Company ─────────────────────────────────────────────
        company_data = item.get('company', {})
        company_name = (company_data.get('display_name') or '').strip()
        if not company_name:
            company_name = 'Unknown Company'

        company = self._get_or_create_company(company_name, item, meta)

        # ── Filter: Max jobs per company (Diversity) ────────────
        if Job.objects.filter(company=company, is_active=True).count() >= 10:
            return False

        # ── Dedup: skip if a punctuation/case variant of this title
        #    already exists for this company. Catches Adzuna re-posts
        #    like "Coordinator - X" vs "Coordinator – X" without merging
        #    genuinely different listings (different cities, levels, etc.).
        norm = normalize_title(title)
        existing_titles = Job.objects.filter(company=company).values_list('title', flat=True)
        if any(normalize_title(t) == norm for t in existing_titles):
            return False

        # ── Slug (unique) ──────────────────────────────────────
        base_slug = slugify(f"{title}-{company_name}")[:40]
        stable_id = hashlib.md5(
            f"{title}{company_name}".encode()
        ).hexdigest()[:4]
        slug = f"{base_slug}-{stable_id}"

        # Ensure slug uniqueness (if collisions occur)
        counter = 1
        original_slug = slug
        while Job.objects.filter(slug=slug).exists():
            # If same title+company already exists, it should have been caught by dedup 
            # on line 273, but this handles edge cases.
            slug = f"{original_slug}-{counter}"
            counter += 1

        # ── Location ───────────────────────────────────────────
        location_data = item.get('location', {})
        location = (location_data.get('display_name') or '').strip()
        if not location:
            location = meta['country_name']

        # Extract region from location areas
        areas = location_data.get('area', [])
        region = areas[0] if areas else ''

        # ── Remote detection ───────────────────────────────────
        description_raw = item.get('description', '') or ''
        
        # ── Filter: Low quality listings ────────────────────────
        if "Content below for Recruitment purposes only" in description_raw:
            return False

        # ── Filter: Low-end / Retail jobs ──────────────────────
        low_end_keywords = ['Driver', 'Delivery', 'Barista', 'Cleaner', 'Warehouse', 'Sainsbury', 'Argos', 'Tesco', 'Lidl', 'Aldi', 'Customer Advisor']
        for kw in low_end_keywords:
            if kw.lower() in title.lower() or kw.lower() in company_name.lower():
                return False

        combined_text = f"{title} {description_raw}".lower()
        is_remote = force_remote or 'remote' in combined_text or 'work from home' in combined_text

        # ── Salary ─────────────────────────────────────────────
        salary_min = item.get('salary_min')
        salary_max = item.get('salary_max')

        # ── Category ───────────────────────────────────────────
        category = self._detect_category(title)
        category_name = category.name if category else 'General'

        # ── Requirements (Dynamic & Professional) ───────────────
        req_list = CATEGORY_DETAILS.get(category_name, {}).get('requirements', [
            "Excellent communication and interpersonal skills.",
            "Strong organizational and time management abilities.",
            "Ability to work effectively both independently and in a team.",
            "A proactive and positive attitude towards learning.",
            "Relevant degree or equivalent professional experience."
        ])
        requirements_html = "<ul>" + "".join([f"<li>{r}</li>" for r in req_list]) + "</ul>"

        # ── Description (Expanded & Professional) ──────────────
        original_desc = re.sub(r'<[^>]+>', '', description_raw).strip()
        
        full_description = self._rewrite_with_ai(title, company_name, original_desc, category_name)
        if full_description:
            self.ai_ok += 1
        else:
            if self.ai_enabled:
                self.ai_fallback += 1
            # Fallback
            extra_desc = CATEGORY_DETAILS.get(category_name, {}).get('extra_desc',
                "We are looking for a dedicated individual to join our growing team. "
                "In this role, you will have the opportunity to work on meaningful projects "
                "that impact our customers every day. We value innovation, integrity, and a "
                "commitment to excellence.")
            full_description = f"<p>{original_desc}</p><p>{extra_desc}</p>"

        # ── Country name ───────────────────────────────────────
        country_names = {
            'us': 'United States',
            'gb': 'United Kingdom',
            'ng': 'Nigeria',
        }

        # ── Create the Job ─────────────────────────────────────
        job = Job.objects.create(
            title=title[:300],
            slug=slug,
            company=company,
            category=category,
            description=full_description,
            requirements=requirements_html,
            location=location[:200],
            region=region[:100] if region else '',
            country=meta['country_name'],
            is_remote=is_remote,
            remote_type='remote' if is_remote else '',
            job_type='full-time',
            experience_level='entry',
            salary_min=salary_min,
            salary_max=salary_max,
            salary_currency=meta['currency'],
            salary_period='annual' if salary_min else '',
            apply_url=item.get('redirect_url') or 'https://www.jobfoundryhub.com/submit-resume/',
            is_active=True,
            is_featured=False,
            expires_at=timezone.now() + timedelta(days=30),
        )

        # Notify Google Indexing API
        try:
            domain = os.environ.get('SITE_DOMAIN', 'https://jobfoundryhub.com')
            job_url = f"{domain}/job-listings/{job.slug}/"
            notify_google(job_url, action="URL_UPDATED")
        except Exception as e:
            self.stderr.write(self.style.WARNING(f"  ⚠️  Indexing API error: {e}"))

        self.stdout.write(f'  ✅ Saved: {title[:60]} at {company_name}')
        return True

    def _rewrite_with_ai(self, title, company_name, original_desc, category_name):
        """Rewrite a job description with Google Gemini. Returns clean HTML or None."""
        if not self.ai_enabled:
            return None

        prompt = (
            "You are an expert HR copywriter that creates compelling, unique job "
            "descriptions formatted in HTML.\n\n"
            f"Write a professional, engaging 2-3 paragraph job description for the position of "
            f"'{title}' at '{company_name}'. The role falls under the '{category_name}' category. "
            f"Here is the raw description from the job board to base it on:\n{original_desc}\n\n"
            "Format the output as clean HTML using only <p> tags. Do not use <h1>, <h2>, or <ul> tags. "
            "Do not wrap the output in markdown code fences. "
            "Make it sound unique, exciting, and optimized for an entry-level/graduate audience."
        )

        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 1200},
        }

        # One retry: respect the rolling budget, and on a 429 try the next key.
        for attempt in range(2):
            self.limiter.acquire()
            key = self.limiter.next_key()
            try:
                resp = requests.post(
                    GEMINI_ENDPOINT,
                    headers={'x-goog-api-key': key, 'Content-Type': 'application/json'},
                    json=payload,
                    timeout=40,
                )
                if resp.status_code == 429:
                    # Quota hit despite pacing — back off briefly and rotate key.
                    if attempt == 0:
                        time.sleep(5)
                        continue
                    self.stderr.write(self.style.WARNING('  ⚠️  Gemini rate-limited (429), using template.'))
                    return None
                resp.raise_for_status()
                data = resp.json()
                parts = (
                    data.get('candidates', [{}])[0]
                        .get('content', {})
                        .get('parts', [])
                )
                text = ''.join(p.get('text', '') for p in parts).strip()
                text = self._strip_code_fences(text)
                return text or None
            except Exception as e:
                self.stderr.write(self.style.WARNING(f'  ⚠️  Gemini error: {str(e)[:120]}'))
                return None
        return None

    @staticmethod
    def _strip_code_fences(text):
        """Remove ```html ... ``` wrappers the model sometimes adds."""
        t = text.strip()
        if t.startswith('```'):
            t = re.sub(r'^```[a-zA-Z]*\n?', '', t)
            t = re.sub(r'\n?```$', '', t).strip()
        return t

    # ─────────────────────────────────────────────────────────────
    #  COMPANY
    # ─────────────────────────────────────────────────────────────
    def _get_or_create_company(self, name, item, meta):
        """Get or create a Company record with optional logo fetch."""
        slug = slugify(name)[:50]
        if not slug:
            slug = f"company-{random.randint(10000, 99999)}"

        company, created = Company.objects.get_or_create(
            slug=slug,
            defaults={
                'name': name[:200],
                'description': f'{name} is a company hiring entry-level talent.',
                'industry': self._guess_industry(item),
                'size': '51-200',
                'location': self._extract_location(item, meta),
                'website': '',
                'is_active': True,
            }
        )

        # Try to fetch a logo for new companies
        if created:
            self._try_fetch_logo(company, name)

        return company

    def _guess_industry(self, item):
        """Guess the industry from the Adzuna category tag."""
        cat = item.get('category', {})
        label = cat.get('label', '') or ''
        if label:
            return label[:100]
        return 'General'

    def _extract_location(self, item, meta):
        """Pull the company location from the job result."""
        loc = item.get('location', {})
        display = loc.get('display_name', '')
        return display[:200] if display else meta['country_name']

    def _try_fetch_logo(self, company, name):
        """
        Download logo from Clearbit and save to Cloudinary
        via Django's ImageField. This is permanent storage.
        Only runs for newly created companies with no logo.
        """
        from django.core.files.base import ContentFile
        
        domain = self._guess_domain(name)
        if not domain:
            return

        logo_url = f'https://www.google.com/s2/favicons?sz=128&domain={domain}'
        try:
            resp = requests.get(
                logo_url,
                timeout=5,
                headers={"User-Agent": "JobFoundryHub/1.0"},
                allow_redirects=True
            )
            if resp.status_code == 200 and len(resp.content) > 100:
                # Save image content directly to Cloudinary 
                # via Django's DEFAULT_FILE_STORAGE
                filename = f"{re.sub(r'[^a-z0-9]', '', name.lower())}_logo.png"
                company.logo.save(
                    filename,
                    ContentFile(resp.content),
                    save=True  # saves company record immediately
                )
                self.stdout.write(
                    f'     🖼  Logo saved for: {name}'
                )
        except Exception as e:
            # Fail silently — letter avatar will show as fallback
            pass

    def _guess_domain(self, name):
        """
        Guess a company's website domain from their name.
        Tries curated list first, then falls back to 
        cleaning the name and appending .com
        """
        clean = name.lower().strip()

        # 1. Check curated known domains first
        for key, domain in KNOWN_DOMAINS.items():
            if key in clean:
                return domain

        # 2. Remove common suffixes that are not part of domain
        suffixes = [
            ' inc', ' ltd', ' llc', ' corp', ' corporation',
            ' limited', ' group', ' holdings', ' services',
            ' solutions', ' technologies', ' technology', 
            ' consulting', ' international', ' global',
            ' uk', ' us', ' usa', ' plc', ' co'
        ]
        for suffix in suffixes:
            clean = clean.replace(suffix, '')
        
        # 3. Remove all non-alphanumeric characters
        simple = re.sub(r'[^a-z0-9]', '', clean.strip())
        
        if len(simple) >= 3:
            return f'{simple}.com'
        
        return None

    # ─────────────────────────────────────────────────────────────
    #  CATEGORY DETECTION
    # ─────────────────────────────────────────────────────────────
    def _detect_category(self, title):
        """Detect the job category from the title using keyword matching."""
        title_lower = title.lower()

        for keywords, cat_name in CATEGORY_MAP:
            if any(kw in title_lower for kw in keywords):
                cat, _ = JobCategory.objects.get_or_create(
                    slug=slugify(cat_name),
                    defaults={
                        'name': cat_name,
                        'icon': 'briefcase',
                        'description': f'{cat_name} jobs and opportunities.',
                    }
                )
                return cat

        # Default: General
        cat, _ = JobCategory.objects.get_or_create(
            slug='general',
            defaults={
                'name': 'General',
                'icon': 'briefcase',
                'description': 'General job opportunities.',
            }
        )
        return cat

    # ─────────────────────────────────────────────────────────────
    #  CLEANUP
    # ─────────────────────────────────────────────────────────────
    def _delete_dummy_data(self):
        """Remove old seed/dummy jobs and companies."""
        # Delete jobs with seed slugs (ending in -1234)
        dummy_jobs = Job.objects.filter(slug__endswith='-1234')
        count = dummy_jobs.count()
        dummy_jobs.delete()
        self.stdout.write(f'🗑  Deleted {count} dummy jobs')

        # Delete orphaned companies (no jobs)
        orphaned = Company.objects.filter(job__isnull=True)
        orphan_count = orphaned.count()
        orphaned.delete()
        self.stdout.write(f'🗑  Deleted {orphan_count} orphaned companies')
