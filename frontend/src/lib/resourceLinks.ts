export type ResourceKind = 'plan' | 'review' | 'memory' | 'pr' | 'repo' | 'repo-link' | 'workspace' | 'sandbox' | 'artifact'

export interface ResourceLink {
  kind: ResourceKind
  path: string
  ref: string
  line: number | null
}

const kinds = new Set<string>(['plan', 'review', 'memory', 'pr', 'repo', 'repo-link', 'workspace', 'sandbox', 'artifact'])
const captions: Partial<Record<ResourceKind, string>> = { plan: '方案 #', review: '评审 #', pr: 'PR #' }

export function resourceKey(link: ResourceLink): string {
  return JSON.stringify([link.kind, link.path, link.ref])
}

export function resourceTitle(link: ResourceLink): string {
  const name = link.path.split('/').at(-1) || '仓库记忆'
  const prefix = captions[link.kind]
  return prefix ? prefix + name : link.kind === 'artifact' ? '交付物' : name
}

export function resourceUrl(sessionId: string, link: ResourceLink, offset = 0, version?: string): string {
  const path = link.path.split('/').map(encodeURIComponent).join('/')
  const params = new URLSearchParams()
  if (link.ref) params.set('ref', link.ref)
  if (link.line && !offset) params.set('line', String(link.line))
  if (offset) params.set('offset', String(offset))
  if (version) params.set('version', version)
  return `/sessions/${encodeURIComponent(sessionId)}/resources/${link.kind}/${path}${params.size ? '?' + params : ''}`
}

function lineNumber(text: string | null | undefined): number | null {
  if (!text || !/^\d+$/.test(text)) return null
  const line = Number(text)
  return line > 0 && line <= 10_000_000 ? line : null
}

export function normalizeFileLineLink(href: string): string {
  return /^[^/?#]+\.[^:/?#]+:\d+(?::\d+)?(?:[?#]|$)/.test(href) ? './' + href : href
}

/** Internal resources belong to the current chat; other web links keep their normal navigation. */
export function parseResourceLink(
  href: string, sessionId: string, repoUrl: string | null | undefined, origin: string,
): ResourceLink | null {
  const raw = href.trim()
  if (!raw || raw.startsWith('#') || raw.includes('\\')) return null
  try {
    const normalized = normalizeFileLineLink(raw)
    const url = new URL(normalized, origin)
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null
    const line = lineNumber(url.hash.match(/^#L?(\d+)(?:-L?\d+)?$/i)?.[1] || url.searchParams.get('line'))
    const ref = url.searchParams.get('ref') || ''
    const path = decodeURIComponent(url.pathname)
    const resource = (kind: ResourceKind, name: string, revision = ''): ResourceLink => ({
      kind, path: name, ref: revision, line,
    })
    const repo = repoUrl ? new URL(repoUrl) : null
    const repoPath = repo?.pathname.replace(/\/$/, '').replace(/\.git$/i, '')
    const repoName = repoPath?.split('/').at(-1)
    if (repo && repoPath && repo.host === url.host &&
        path.toLowerCase().startsWith(repoPath.toLowerCase() + '/')) {
      const suffix = path.slice(repoPath.length + 1)
      const pr = suffix.match(/^pulls?\/(\d+)(?:\/|$)/)
      if (pr?.[1]) return resource('pr', pr[1])
      if (suffix.startsWith('blob/') && suffix.slice(5).includes('/')) {
        return resource('repo-link', suffix.slice(5))
      }
      return null
    }
    if (url.origin !== origin) return null
    const canonical = path.match(/^\/(?:sessions\/([^/]+)\/)?resources\/([^/]+)(?:\/(.*))?$/)
    if (canonical) {
      const [, owner, kind, name = ''] = canonical
      if ((owner && owner !== sessionId) || !kind || !kinds.has(kind) ||
          url.searchParams.has('download') || url.searchParams.has('inline')) return null
      return resource(kind as ResourceKind, name, kind === 'repo' ? ref : '')
    }
    const location = path.match(/:(\d+)(?::\d+)?$/)
    const file = location ? path.slice(0, -location[0].length) : path
    const fileLink = (kind: ResourceKind, name: string): ResourceLink => ({
      ...resource(kind, name), line: line ?? lineNumber(location?.[1]),
    })
    if (repoName && file.startsWith(`/ai_coding/project/${repoName}/`)) {
      return fileLink('workspace', file.slice(`/ai_coding/project/${repoName}/`.length))
    }
    const sandbox = file.match(/^\/ai_coding\/(output|tmp)\/(.+)$/)
    if (sandbox) return fileLink('sandbox', `${sandbox[1]}/${sandbox[2]}`)
    const skill = file.match(/^\/ai_coding\/skill-creator\/(.+)$/)
    if (skill?.[1]) {
      const [area, owner] = skill[1].split('/')
      if (['drafts', 'imports', 'dependencies'].includes(area) && owner !== sessionId) return null
      return fileLink('sandbox', 'skill-creator/' + skill[1])
    }
    if (file.startsWith('/tmp/')) return fileLink('sandbox', 'system-tmp/' + file.slice(5))
    if (repoPath) {
      const memory = file.match(/^\/memories\/(?:github|gitee)(\/[^/]+\/[^/]+)\/(.+)$/)
      if (memory?.[1]?.toLowerCase() === repoPath.toLowerCase()) {
        return resource('memory', memory[2] || '')
      }
    }
    if (normalized.startsWith('/') || /^[a-z][a-z\d+.-]*:/i.test(normalized)) return null
    const looksLikeFile = /(?:\.[^./]+|\/(?:Dockerfile|Makefile|LICENSE|README|Jenkinsfile))$/i.test(file)
    if (/^\/[^/]/.test(file) && (looksLikeFile || raw.startsWith('./') || line || location)) {
      return { ...fileLink(ref ? 'repo' : 'workspace', file.slice(1)), ref }
    }
    return null
  } catch {
    return null
  }
}
