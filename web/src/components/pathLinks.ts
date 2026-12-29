// Bare filenames need a familiar extension to avoid linking domains and dotted prose.
// Explicit prefixes, trailing slashes and Markdown destinations also allow directories.
const FILENAME = /\.(?:mdx?|markdown|txt|pdf|html?|css|[cm]?[jt]sx?|jsonl?|ya?ml|toml|xml|csv|tsv|log|sh|py|rs|go|rb|java|c|cpp|h|sql|mp[34]|wav|ogg|webm|mov|zip|bin|exe)$/i;
const IMAGE = /\.(?:png|jpe?g|gif|webp|avif|bmp|ico|svg)$/i;

export function withoutLineSuffix(path: string) {
  return path.replace(/(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)$/, "");
}

export function isImagePath(path: string) {
  const base = withoutLineSuffix(path);
  return IMAGE.test(base) && !/^(?:[a-z][\w+.-]*:|\/\/|[#?])/i.test(base.replace(/^file:\/\/\//i, "/"));
}

const knownFilename = (name: string) => FILENAME.test(name) || IMAGE.test(name);

// Consume whole web URLs first so query values and fragments cannot become file links.
const PATH = /https?:\/\/[^\s<>"'、。」）]+|(?<![\w@./:])(?:file:\/\/\/|(?:~|\.{1,2})?\/)?[\p{L}\p{M}\p{N}_+~%.-]+(?:\/[\p{L}\p{M}\p{N}_+~%.-]+)*\/?(?::\d+(?:-\d+)?)?/giu;
const SPACED_SUFFIX = /^(?: +[\p{L}\p{M}\p{N}_+-]+){1,12}\.[a-zA-Z0-9]+(?::\d+(?:-\d+)?)?/u;

export function destination(href: string) {
  try {
    return decodeURIComponent(href.replace(/^file:\/\/\//i, "/"));
  } catch {
    return href;
  }
}

export function* pathLinks(text: string, code = false) {
  let end = 0;
  for (const match of text.matchAll(PATH)) {
    const start = match.index;
    if (start < end || /^https?:\/\//i.test(match[0])) continue;
    let path = match[0].replace(/\.+$/, "");
    // Japanese particles can follow an extension without intervening whitespace.
    path = path.replace(/(\.[a-z0-9]+)[ぁ-ん][^/]*$/i, "$1");
    const slash = path.includes("/");
    const base = withoutLineSuffix(path);
    if (/^and\/or$/i.test(base)) continue;
    const name = base.slice(base.lastIndexOf("/") + 1);
    if (slash && name && !name.includes(".")) {
      const suffix = SPACED_SUFFIX.exec(text.slice(start + path.length));
      if (suffix && knownFilename(suffix[0].split(":")[0]) && (code || !/^ +(and|or|to|in|for|is) /i.test(suffix[0]))) {
        path += suffix[0];
      }
    }
    const explicit = /^(?:file:\/\/\/|~\/|\.{1,2}\/|\/)/i.test(path);
    const relative = slash && (path.endsWith("/") || (code && path === text) || /\.[a-z0-9]+(?::\d+(?:-\d+)?)?$/i.test(path));
    if (!explicit && !relative && !knownFilename(base)) continue;

    const target = /^file:\/\/\//i.test(path) ? destination(path) : path;
    yield { start, path, target };
    end = start + path.length;
  }
}
