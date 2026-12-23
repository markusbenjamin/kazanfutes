const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
class Node {
    constructor(tag,text='') { this.tag=tag;this.children=[];this.text=text; }
    append(node) { this.children.push(node); }
    get textContent() { return this.text+this.children.map(node=>node.textContent).join(''); }
    set textContent(text) { this.text=text;this.children=[]; }
}
const source=fs.readFileSync('docs/admin_message.js','utf8');
const context=vm.createContext({URL,document:{createElement:tag=>new Node(tag),
    createTextNode:text=>new Node('#text',text)}});
vm.runInContext(source.slice(source.indexOf('function adminMessageLink('),source.indexOf('function formatAdminMessage(')),context);
function render(text) {
    const root=new Node('p');context.root=root;context.text=text;
    vm.runInContext('appendAdminMessageInline(root,text)',context);
    const links=[];
    const visit=node=>{if(node.tag==='a')links.push(node);node.children.forEach(visit);};visit(root);
    return {root,links};
}
const plain='Részletek: https://example.com/help?lang=hu&room=1#today. Másik: www.example.org/info, email: mailto:test@example.com.';
const {root,links}=render(plain);
assert.equal(root.textContent,plain,'Linkification preserves all message text and punctuation');
assert.deepEqual(links.map(link=>link.href),[
    'https://example.com/help?lang=hu&room=1#today','https://www.example.org/info','mailto:test@example.com']);
for(const link of links.slice(0,2)) {
    assert.equal(link.target,'_blank','Web links preserve the open dashboard');
    assert.equal(link.rel,'noopener noreferrer');
}
assert.equal(links[2].target,undefined,'Mail links keep their normal mailto behavior');
for(const [text,href] of [
    ['(https://example.org/help).','https://example.org/help'],
    ['https://example.org/Example_(test).','https://example.org/Example_(test)'],
    ['[https://example.org/help],','https://example.org/help'],
    ['HTTPS://EXAMPLE.ORG/help!','https://example.org/help']]) {
    const result=render(text);assert.equal(result.root.textContent,text);assert.equal(result.links[0].href,href);
}
const formatted=render('**Fontos https://example.org/help** és *www.example.org* — [Leírás](https://example.org/doc).');
assert.equal(formatted.links.length,3,'Links work inside emphasis as well as existing Markdown links');
assert.equal(formatted.links[2].textContent,'Leírás');
assert.equal(formatted.links[2].href,'https://example.org/doc');
assert.ok(formatted.root.children.some(node=>node.tag==='strong'));
assert.ok(formatted.root.children.some(node=>node.tag==='em'));
const unsafe='<img src=x onerror=alert(1)> [Unsafe](javascript:alert(1)) [Data](data:text/html,test)';
const literal=render(unsafe);
assert.equal(literal.links.length,0);
assert.equal(literal.root.textContent,unsafe,'Unsafe links and HTML stay literal text');
assert.ok(literal.root.children.every(node=>node.tag==='#text'));
assert.equal(render('Nothing to link here.').links.length,0);
console.log('Admin links: plain URLs, www, mailto, punctuation, query strings, balanced parentheses, Markdown/emphasis and safe literal text passed.');
