import { defineConfig } from 'vitepress'

export default defineConfig({
  title: 'coban',
  description: 'Run coding agents in parallel from one workspace.',
  base: '/coban/',
  lang: 'en-US',
  appearance: 'dark',
  cleanUrls: true,
  lastUpdated: true,
  markdown: {
    config(md) {
      md.core.ruler.after('inline', 'coban-github-links', (state) => {
        for (const token of state.tokens) {
          if (token.type !== 'inline') continue
          for (const child of token.children ?? []) {
            if (child.type !== 'link_open') continue
            const href = child.attrGet('href')
            const match = href?.match(/^(?:\.\.\/)+(.+)$/)
            const target = match?.[1]
            if (target) child.attrSet('href', `https://github.com/thrapai/coban/blob/master/${target}`)
          }
        }
      })
    },
  },
  head: [['link', { rel: 'icon', href: '/coban/assets/favicon.svg' }]],
  themeConfig: {
    logo: '/assets/coban-mark.svg',
    siteTitle: 'coban',
    search: { provider: 'local' },
    nav: [
      { text: 'Getting started', link: '/getting-started' },
      {
        text: 'Guides',
        activeMatch: '/(usage|configuration|agents|runtimes|panel|github|troubleshooting|shot|development)',
        items: [
          {
            text: 'Use',
            items: [
              { text: 'Usage', link: '/usage' },
              { text: 'Configuration', link: '/configuration' },
              { text: 'Agents', link: '/agents' },
              { text: 'Runtimes', link: '/runtimes' },
              { text: 'Panel', link: '/panel' },
              { text: 'Screenshots', link: '/shot' },
              { text: 'GitHub and gh', link: '/github' },
              { text: 'Troubleshooting', link: '/troubleshooting' },
            ],
          },
          {
            text: 'Contribute',
            items: [
              { text: 'Development', link: '/development' },
              { text: 'Contributing', link: 'https://github.com/thrapai/coban/blob/master/CONTRIBUTING.md' },
            ],
          },
        ],
      },
      { text: 'Known issues', link: 'https://github.com/thrapai/coban/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue' },
    ],
    sidebar: [
      {
        text: 'Guides',
        items: [
          { text: 'Getting started', link: '/getting-started' },
          { text: 'GitHub and gh', link: '/github' },
          { text: 'Known issues', link: 'https://github.com/thrapai/coban/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue' },
          { text: 'Contributing', link: 'https://github.com/thrapai/coban/blob/master/CONTRIBUTING.md' },
          { text: 'Usage', link: '/usage' },
          { text: 'Configuration', link: '/configuration' },
          { text: 'Agents', link: '/agents' },
          { text: 'Runtimes', link: '/runtimes' },
          { text: 'Panel', link: '/panel' },
          { text: 'Screenshots', link: '/shot' },
          { text: 'Troubleshooting', link: '/troubleshooting' },
          { text: 'Development', link: '/development' },
        ],
      },
    ],
    socialLinks: [{ icon: 'github', link: 'https://github.com/thrapai/coban' }],
    footer: {
      message: 'MIT licence',
      copyright: '<a href="https://github.com/thrapai/coban">GitHub</a> · <a href="https://github.com/thrapai/coban/issues">Issues</a>',
    },
  },
})
