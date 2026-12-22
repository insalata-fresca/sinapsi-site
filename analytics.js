// The collector checks the same paths and labels against its site.json.
(() => {
  const hostname = 'sinapsi.insalata-fresca.ch';
  const website = 'bafaf651-4991-4284-9911-19354564cc5c';
  const pages = /^\/(?:index|canon|canon-field-audit|cervello|control-room|corridor|data-platform|evidence|factory|go-vs-csharp|governance|knowledge|personal-data|rattle-corridor-experiment)(?:\.html)?$/;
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
  const repoLabels = new Set(['sinapsi-design', 'sinapsi-mcp']);
  const essayLabels = new Set([
    '01-documentation-that-cannot-lie', '02-grounding-the-agent', '03-the-trust-plane',
    '05-journey-first-design', '09-missions-not-chats', '10-the-tool-plane',
    '11-identity-and-secrets', '12-the-decision-trail', '13-continuous-trust',
    '14-four-blocks', '15-thin-applications', '16-the-data-spine', '17-the-knowledge-service',
    '18-honest-labels', '19-the-control-room', '20-field-lessons',
  ]);
  const repos = new Map([...repoLabels].map(repo => [github + repo, repo]));
  const essays = new Map([...essayLabels].map(slug => [github + 'sinapsi-design/blob/main/' + slug + '.md', slug]));

  const campaign = new URLSearchParams('utm_source=linkedin&utm_medium=social&utm_campaign=paper-launch');
  const query = new URLSearchParams(location.search);
  const tagged = [...campaign].every(([key, value]) =>
    query.getAll(key).length === 1 && query.get(key) === value);
  const page = { website, hostname, url: tagged ? path + '?' + campaign : path };
  if (document.referrer) {
    const origin = new URL(document.referrer).origin;
    if (['https://www.linkedin.com', 'https://linkedin.com', 'https://x.com', 'https://t.co'].includes(origin)) page.referrer = origin;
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
    } else if (repos.has(link.href)) {
      window.umami?.track('github_click', { repo: repos.get(link.href) });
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
