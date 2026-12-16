// A small YAML reader for the brain's config files (lanes.yaml, access-matrix.yaml): the same subset as
// brain-tools/lib/yamlmini.py: mappings, block lists, inline [a, b] and {a: b}, quoted and plain scalars,
// null / true / false / numbers, and comments. Not for general YAML.
function stripComment(line) {
  let out = '';
  let quote = null;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quote) {
      out += ch;
      if (ch === quote && line[i - 1] !== '\\') quote = null;
      continue;
    }
    if (ch === "'" || ch === '"') quote = ch;
    else if (ch === '#' && (i === 0 || ' \t'.includes(line[i - 1]))) break;
    out += ch;
  }
  return out.replace(/\s+$/, '');
}

function splitInline(body) {
  const parts = [];
  let depth = 0;
  let quote = null;
  let cur = '';
  for (let i = 0; i < body.length; i++) {
    const ch = body[i];
    if (quote) {
      cur += ch;
      if (ch === quote && body[i - 1] !== '\\') quote = null;
      continue;
    }
    if (ch === "'" || ch === '"') quote = ch;
    else if ('[{'.includes(ch)) depth++;
    else if (']}'.includes(ch)) depth--;
    else if (ch === ',' && depth === 0) {
      parts.push(cur.trim());
      cur = '';
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
}

function splitKey(text) {
  let quote = null;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quote) {
      if (ch === quote) quote = null;
      continue;
    }
    if ((ch === "'" || ch === '"') && i === 0) {
      quote = ch;
      continue;
    }
    if (ch === ':' && (i + 1 === text.length || ' \t'.includes(text[i + 1]))) {
      let key = text.slice(0, i).trim();
      if (key.length >= 2 && key[0] === key.at(-1) && `'"`.includes(key[0])) key = key.slice(1, -1);
      return [key, text.slice(i + 1).trim()];
    }
  }
  return null;
}

function scalar(tok) {
  tok = tok.trim();
  if (tok === '') return null;
  if (tok[0] === '[' && tok.endsWith(']')) return splitInline(tok.slice(1, -1)).map(scalar);
  if (tok[0] === '{' && tok.endsWith('}')) {
    const out = {};
    for (const p of splitInline(tok.slice(1, -1))) {
      const kv = splitKey(p);
      if (!kv) throw new Error(`bad inline mapping entry: ${p}`);
      out[kv[0]] = scalar(kv[1]);
    }
    return out;
  }
  if (tok.length >= 2 && tok[0] === '"' && tok.at(-1) === '"') return JSON.parse(tok);
  if (tok.length >= 2 && tok[0] === "'" && tok.at(-1) === "'") return tok.slice(1, -1).replace(/''/g, "'");
  const low = tok.toLowerCase();
  if (low === 'null' || low === '~') return null;
  if (low === 'true') return true;
  if (low === 'false') return false;
  if (/^[-+]?\d+(\.\d+)?$/.test(tok)) return Number(tok);
  return tok;
}

export function loadYaml(text) {
  const lines = text.split('\n').map(stripComment)
    .map((l) => ({ indent: l.length - l.trimStart().length, text: l.trim() }))
    .filter((l) => l.text && l.text !== '---');
  let i = 0;
  function block(indent) {
    if (i >= lines.length) return null;
    return lines[i].text.startsWith('- ') || lines[i].text === '-' ? list(lines[i].indent) : map(lines[i].indent);
  }
  function valueAfter(rest, indent) {
    if (rest !== '') return scalar(rest);
    if (i < lines.length && lines[i].indent > indent) return block(lines[i].indent);
    if (i < lines.length && lines[i].indent === indent && lines[i].text.startsWith('- ')) return list(indent);
    return null;
  }
  function map(indent) {
    const out = {};
    while (i < lines.length && lines[i].indent === indent && !lines[i].text.startsWith('- ')) {
      const kv = splitKey(lines[i].text);
      if (!kv) throw new Error(`expected "key: value" at: ${lines[i].text}`);
      i++;
      out[kv[0]] = valueAfter(kv[1], indent);
    }
    return out;
  }
  function list(indent) {
    const out = [];
    while (i < lines.length && lines[i].indent === indent && (lines[i].text.startsWith('- ') || lines[i].text === '-')) {
      const rest = lines[i].text.slice(1).trim();
      i++;
      const kv = rest && !/^[[{'"]/.test(rest) ? splitKey(rest) : null;
      if (kv) {
        // "- key: v" opens a mapping whose other keys sit two columns further in
        const item = { [kv[0]]: valueAfter(kv[1], indent + 2) };
        if (i < lines.length && lines[i].indent === indent + 2) Object.assign(item, map(indent + 2));
        out.push(item);
      } else out.push(rest ? scalar(rest) : valueAfter('', indent));
    }
    return out;
  }
  return lines.length ? block(0) : null;
}
