#!/usr/bin/env node
// Convert the browser's own alert, confirm and prompt calls in page
// templates to the in-page swfDialog of the base template (Torre Wenaus,
// 2026-12-08: "absolutely no browser popups anywhere ever").
//
// Each inline <script> block is parsed with the JavaScript parser bundled
// in node (run with --expose-internals), its Django template tags first
// replaced by placeholders of the same length so that every offset stays
// the template's own. Each call becomes an awaited swfDialog call of the
// same arguments, and the function around it is made async. A call is left
// for a hand conversion, and reported, where that change could alter what
// the page does:
//   - it is outside any function (a classic script cannot await there);
//   - the function around it returns a value, which its callers would
//     receive as a promise once it is async;
//   - that function calls preventDefault, stopPropagation or sets
//     returnValue, which an await would make too late;
//   - that function is a callback of forEach, map, filter, some or every,
//     which do not wait for an async callback.
// A block that does not parse is reported and left as it is. Event
// attributes (onclick="return confirm(...)") are reported for the
// data-swf-confirm attribute of the base template.
//
// Usage:
//   node --expose-internals scripts/convert_page_popups.js [--write] FILE...
// Without --write it reports what it would change.

const fs = require('fs');
const acorn = require('internal/deps/acorn/acorn/dist/acorn');
const walk = require('internal/deps/acorn/acorn-walk/dist/walk');

const NAMES = new Set(['alert', 'confirm', 'prompt']);
const SCRIPT = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
const TAG = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\}/g;
const ATTR = /\bon[a-z]+="[^"]*(?<![\w.$])(alert|confirm|prompt)\(/g;
const ITERATORS = new Set(['forEach', 'map', 'filter', 'some', 'every']);

// The script with each template tag replaced by a placeholder of the same
// length: an output tag by 0 and spaces, a block tag or comment by spaces;
// newlines are kept.
function neutralize(js) {
  return js.replace(TAG, (t) => {
    const keep = (s) => s.replace(/[^\n]/g, ' ');
    return t.startsWith('{{') ? '0' + keep(t.slice(1)) : keep(t);
  });
}

function popupName(call) {
  const c = call.callee;
  if (c.type === 'Identifier' && NAMES.has(c.name)) return c.name;
  if (c.type === 'MemberExpression' && !c.computed
      && c.object.type === 'Identifier' && c.object.name === 'window'
      && NAMES.has(c.property.name)) return c.property.name;
  return null;
}

const isFunction = (n) => ['FunctionDeclaration', 'FunctionExpression',
                           'ArrowFunctionExpression'].includes(n.type);

// Why converting the call inside fn could change behaviour, or ''.
function risk(fn, ancestors, src) {
  if (fn.async) return '';
  let why = '';
  walk.recursive(fn.body, null, {
    Function() {},  // nested functions are their own business
    ReturnStatement(n) { if (n.argument && !why) why = 'returns a value'; },
    MemberExpression(n, st, c) {
      const p = n.property && (n.property.name || n.property.value);
      if (['preventDefault', 'stopPropagation', 'stopImmediatePropagation',
           'returnValue'].includes(p) && !why) why = `uses ${p}`;
      c(n.object, st);
    },
  });
  if (fn.type === 'ArrowFunctionExpression' && fn.expression) {
    // An expression body is returned; harmless only when it is the call.
    const b = fn.body;
    if (!(b.type === 'CallExpression' && popupName(b))) why = why || 'returns a value';
  }
  const parent = ancestors[ancestors.indexOf(fn) - 1];
  if (parent && parent.type === 'CallExpression' && parent.arguments.includes(fn)
      && parent.callee.type === 'MemberExpression'
      && ITERATORS.has(parent.callee.property.name)) {
    why = why || `is a ${parent.callee.property.name} callback`;
  }
  return why;
}

function convertBlock(js, offset, report, label) {
  let ast;
  try {
    ast = acorn.parse(neutralize(js), {ecmaVersion: 'latest', sourceType: 'script'});
  } catch (e) {
    report.push(`${label}: block at offset ${offset} does not parse (${e.message}); not converted`);
    return [];
  }
  const edits = [];
  const asyncDone = new Set();
  walk.ancestor(ast, {
    CallExpression(call, _st, ancestors) {
      const name = popupName(call);
      if (!name) return;
      const line = js.slice(0, call.start).split('\n').length;
      const fn = [...ancestors].reverse().find(isFunction);
      if (!fn) {
        report.push(`${label}: +${line} ${name}( outside any function; convert by hand`);
        return;
      }
      const why = risk(fn, ancestors, js);
      if (why) {
        report.push(`${label}: +${line} ${name}( its function ${why}; convert by hand`);
        return;
      }
      const parent = ancestors[ancestors.length - 2];
      const bare = parent && (parent.type === 'ExpressionStatement'
                              || (parent.type === 'ArrowFunctionExpression' && parent.body === call));
      edits.push({at: call.callee.start, end: call.callee.end,
                  text: (bare ? 'await ' : '(await ') + `swfDialog.${name}`});
      if (!bare) edits.push({at: call.end, end: call.end, text: ')'});
      if (!fn.async && !asyncDone.has(fn)) {
        asyncDone.add(fn);
        const holder = ancestors[ancestors.indexOf(fn) - 1];
        let at = fn.start;
        if (holder && ((holder.type === 'Property' && holder.method)
                       || holder.type === 'MethodDefinition')) at = holder.key.start;
        edits.push({at, end: at, text: 'async '});
      }
    },
  });
  return edits.map((e) => ({...e, at: e.at + offset, end: e.end + offset}));
}

function convertFile(path, write) {
  const text = fs.readFileSync(path, 'utf8');
  const report = [];
  let edits = [];
  for (const m of text.matchAll(SCRIPT)) {
    const start = m.index + m[0].indexOf(m[1]);
    edits = edits.concat(convertBlock(m[1], start, report, path));
  }
  for (const m of text.matchAll(ATTR)) {
    const line = text.slice(0, m.index).split('\n').length;
    report.push(`${path}:${line} ${m[1]}( in an event attribute; use data-swf-confirm`);
  }
  edits.sort((a, b) => b.at - a.at || b.end - a.end);
  let out = text;
  for (const e of edits) out = out.slice(0, e.at) + e.text + out.slice(e.end);
  const calls = edits.filter((e) => e.text.includes('swfDialog.')).length;
  if (write && calls) fs.writeFileSync(path, out);
  return {calls, report};
}

const args = process.argv.slice(2);
const write = args.includes('--write');
let total = 0;
for (const path of args.filter((a) => a !== '--write')) {
  const {calls, report} = convertFile(path, write);
  total += calls;
  if (calls) console.log(`${path}: ${calls} call(s) ${write ? 'converted' : 'to convert'}`);
  report.forEach((r) => console.log('  ' + r));
}
console.log(`${total} call(s) ${write ? 'converted' : 'to convert'}`);
