"""Reproduce HTML research using curl and the Python standard library."""
import collections, hashlib, json, re, subprocess, time
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
class Node:
    def __init__(self, tag='', attrs=(), parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []
    def walk(self):
        yield self
        for c in self.children:
            if isinstance(c, Node): yield from c.walk()
    def text(self):
        return ''.join(c.text() if isinstance(c, Node) else c for c in self.children)
    def has(self, cls): return cls in self.attrs.get('class', '').split()
class Tree(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root = self.cur = Node()
        self.feed(source)
    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs, self.cur); self.cur.children.append(n)
        if tag not in {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}: self.cur = n
    def handle_endtag(self, tag):
        n = self.cur
        while n.parent:
            if n.tag == tag: self.cur = n.parent; break
            n = n.parent
    def handle_data(self, data): self.cur.children.append(data)
def load(path): return Tree(path.read_text()).root

def toc(path):
    root = load(path)
    lists = [n for n in root.walk() if n.has('list-of-fanfic-parts')]
    return [{'id': re.search(r'/([0-9]+)#', n.attrs['href'])[1], 'title': ' '.join(n.text().split()), 'url': 'https://ficbook.net'+n.attrs['href'].split('#')[0]} for ul in lists for n in ul.walk() if n.tag == 'a' and n.has('part-link')]

def main():
    parts = toc(ROOT/'index.html')
    print('TOC', len(parts), flush=True)
    result=[]
    for part in parts:
        path=ROOT/'chapters'/f"{part['id']}.html"
        if not path.exists():
            time.sleep(1)
            p = subprocess.run(['curl','-sS','-L','--compressed','--max-time','40','-D',str(path.with_suffix('.headers.txt')),'-o',str(path),part['url']],capture_output=True)
            if p.returncode: raise RuntimeError(p.stderr.decode())
        source=path.read_text()
        root=Tree(source).root
        contents=[n for n in root.walk() if n.attrs.get('id')=='content']
        match=re.search(r'const textFootnotes\s*=\s*(.*?);\s*ficbookApp',source,re.S)
        notes=json.loads(match[1]) if match else None
        refs=[n.attrs for c in contents for n in c.walk() if n.has('footnote')]
        tags=collections.Counter(n.tag for c in contents for n in c.walk())
        entry={**part,'content_count':len(contents),'text_chars':sum(len(c.text()) for c in contents),'tags':dict(tags),'footnotes':notes,'references':refs,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
        result.append(entry)
        print(part['id'],part['title'],'chars',entry['text_chars'],'notes',len(notes) if notes is not None else None,'refs',len(refs),flush=True)
    (ROOT/'inventory.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
if __name__=='__main__': main()
