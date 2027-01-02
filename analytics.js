// The collector checks the same paths and labels against its site.json.
(() => {
  const hostname = 'sinapsi.insalata-fresca.ch';
  const website = 'bafaf651-4991-4284-9911-19354564cc5c';
  const pages = /^\/(?:index|agents-md-ab-replay|canon|canon-field-audit|cervello|control-room|corridor|cross-provider-review-experiment|data-platform|duplicate-work-enforcement-pilot|evidence|experiments|factory|go-vs-csharp|governance|knowledge|multi-agent-governance-study|personal-data|rattle-contract-adequacy|rattle-corridor-experiment|rattle-extended-core|rattle-nats|review-gate)(?:\.html)?$/;
  const path = location.pathname;
  if (location.origin !== 'https://' + hostname || (path !== '/' && !pages.test(path))) return;
  const preference = document.getElementById('analytics-preference');
  const status = document.getElementById('analytics-status');
  try {
    const disabled = Boolean(localStorage.getItem('umami.disabled'));
    preference.textContent = disabled ? 'Turn analytics on in this browser' : 'Turn analytics off in this browser';
    preference.hidden = false;
    preference.addEventListener('click', () => {
      try {
        if (localStorage.getItem('umami.disabled')) {
          localStorage.removeItem('umami.disabled');
          location.reload();
        } else {
          localStorage.setItem('umami.disabled', '1');
          preference.textContent = 'Turn analytics on in this browser';
          status.textContent = 'Analytics are off in this browser.';
        }
      } catch {
        status.textContent = 'Your browser could not save this preference.';
      }
    });
    if (disabled) {
      status.textContent = 'Analytics are off in this browser.';
      return;
    }
  } catch {
    status.textContent = 'Analytics are off because this browser blocks site storage.';
    return;
  }

  const github = 'https://github.com/insalata-fresca/';
  const repoLabels = new Set(['sinapsi-design', 'sinapsi-mcp', 'sinapsi-sshgw']);
  const essayLabels = new Set([
    '01-documentation-that-cannot-lie', '02-grounding-the-agent', '03-the-trust-plane',
    '05-journey-first-design', '09-missions-not-chats', '10-the-tool-plane',
    '11-identity-and-secrets', '12-the-decision-trail', '13-continuous-trust',
    '14-four-blocks', '15-thin-applications', '16-the-data-spine', '17-the-knowledge-service',
    '18-honest-labels', '19-the-control-room', '20-field-lessons',
  ]);
  const essays = new Map([...essayLabels].map(slug => [github + 'sinapsi-design/blob/main/' + slug + '.md', slug]));
  const publicHost = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63})$/;
  const publicTlds = new Set([
    'ac', 'academy', 'ag', 'ai', 'am', 'app', 'ar', 'art', 'at', 'au', 'audio',
    'be', 'bg', 'biz', 'blog', 'book', 'br', 'build', 'bz', 'bzh',
    'ca', 'cafe', 'cat', 'cc', 'ch', 'chat', 'cl', 'cloud', 'club', 'co', 'codes', 'com', 'community', 'cx', 'cymru', 'cz',
    'de', 'design', 'dev', 'diy', 'dk', 'docs',
    'edu', 'ee', 'email', 'engineering', 'es', 'eu', 'eus',
    'fi', 'fm', 'forum', 'foundation', 'fr', 'fun', 'fyi',
    'gal', 'gg', 'gov', 'gr', 'gs',
    'help', 'hk', 'hn', 'hr', 'hu',
    'id', 'ie', 'il', 'im', 'in', 'info', 'ink', 'institute', 'io', 'is', 'it',
    'jp',
    'kr', 'kz',
    'la', 'lc', 'life', 'link', 'live', 'lol', 'lt', 'lu', 'lv', 'ly',
    'md', 'me', 'media', 'mn', 'moe', 'ms', 'music', 'mx', 'my',
    'net', 'network', 'news', 'nl', 'no', 'nu', 'nz',
    'one', 'online', 'ooo', 'org', 'ovh',
    'page', 'pe', 'ph', 'pk', 'pl', 'press', 'pro', 'pt', 'pub', 'py',
    're', 'read', 'ro', 'rs', 'run',
    'sc', 'science', 'scot', 'se', 'sg', 'sh', 'si', 'site', 'sk', 'so', 'social', 'software', 'space', 'st', 'studio', 'support', 'sx', 'systems',
    'tc', 'tech', 'tf', 'th', 'tk', 'tl', 'tm', 'to', 'today', 'tools', 'top', 'tr', 'tv', 'tw',
    'ua', 'uk', 'university', 'us',
    'vc', 'vg', 'video', 'vip', 'vn',
    'wiki', 'win', 'work', 'world', 'ws', 'wtf',
    'xyz', 'yt', 'za',
  ]);
  const blockedDomains = [
    'insalata-fresca.ch', 'ts.net', 'nip.io', 'sslip.io', 'xip.io',
    'localtest.me', 'lvh.me', 'vcap.me', 'example.com', 'example.net', 'example.org',
  ];
  function publicReferrerOrigin(raw) {
    try {
      const u = new URL(raw);
      const h = u.hostname;
      if (u.protocol !== 'https:' || u.port || !h || h.length > 253) return null;
      const m = publicHost.exec(h);
      if (!m || !publicTlds.has(m[1])) return null;
      if (blockedDomains.some(d => h === d || h.endsWith('.' + d))) return null;
      return u.origin;
    } catch {
      return null;
    }
  }
  function repoFor(href) {
    try {
      const u = new URL(href);
      if (u.origin !== 'https://github.com') return null;
      const parts = u.pathname.split('/').filter(Boolean);
      if (parts[0] !== 'insalata-fresca' || parts.length < 2 || !repoLabels.has(parts[1])) return null;
      if (parts[1] === 'sinapsi-design' && parts[2] === 'blob' && parts[3] === 'main' && (parts[4] || '').endsWith('.md')) return null;
      return parts[1];
    } catch {
      return null;
    }
  }

  const campaign = new URLSearchParams('utm_source=linkedin&utm_medium=social&utm_campaign=paper-launch');
  const query = new URLSearchParams(location.search);
  const tagged = [...campaign].every(([key, value]) =>
    query.getAll(key).length === 1 && query.get(key) === value);
  const page = { website, hostname, url: tagged ? path + '?' + campaign : path };
  if (document.referrer) {
    const refOrigin = publicReferrerOrigin(document.referrer);
    if (refOrigin) page.referrer = refOrigin;
  }

  // Reconstruct every envelope before fetch, including automatic pageviews.
  window.umamiConfig = {
    beforeSend(type, event) {
      if (type !== 'event') return null;
      if (event.name === undefined) return { ...page };
      if (event.name === 'contact_click') return { ...page, name: event.name };
      if (event.name === 'essay_click') {
        const slug = event.data?.essay_slug;
        if (essayLabels.has(slug)) return { ...page, name: event.name, data: { essay_slug: slug } };
      }
      if (event.name === 'github_click') {
        const repo = event.data?.repo;
        if (repoLabels.has(repo)) return { ...page, name: event.name, data: { repo } };
      }
      return null;
    },
  };
  function trackLink(event) {
    const link = event.target.closest?.('a[href]');
    if (!link || event.defaultPrevented) return;
    if (link.id === 'mail' && link.protocol === 'mailto:') {
      window.umami?.track('contact_click');
    } else if (essays.has(link.href)) {
      window.umami?.track('essay_click', { essay_slug: essays.get(link.href) });
    } else {
      const repo = repoFor(link.href);
      if (repo) window.umami?.track('github_click', { repo });
    }
  }
  document.addEventListener('click', trackLink);
  document.addEventListener('auxclick', event => {
    if (event.button === 1) trackLink(event);
  });

  const tracker = document.createElement('script');
  tracker.src = 'https://analytics.insalata-fresca.ch/script.js';
  tracker.crossOrigin = 'anonymous';
  tracker.referrerPolicy = 'no-referrer';
  tracker.integrity = 'sha384-+H+S8+IXyIdeFwBwUTznPUVuSEJt013iJV58K+BGWyDH6mYOXHjf8vcN8xS+4Atg';
  tracker.dataset.websiteId = website;
  tracker.dataset.domains = hostname;
  tracker.dataset.fetchCredentials = 'omit';
  document.head.append(tracker);
})();
