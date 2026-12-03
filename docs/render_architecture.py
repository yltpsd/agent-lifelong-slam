"""Render the focused repository overview using only the Python standard library.

Run: python docs/render_architecture.py
The detailed implementation diagram is linked separately in the README.
"""
import argparse
from html import escape
from pathlib import Path

NODES={
    'AGENT':'Agent client','RUNTIME':'Trusted runtime','EXEC':'Navigation / execution',
    'MEMORY':'Lifelong place memory','MAPS':'Map versions','USER':'User approval',
}
EDGES=[('AGENT','RUNTIME','request'),('USER','RUNTIME','permission'),
       ('RUNTIME','EXEC','accepted_action'),('EXEC','RUNTIME','native_result'),
       ('RUNTIME','MEMORY','read_commit'),('MAPS','RUNTIME','map_context')]

def render(grayscale=False):
    colors={'ink':'#19232d','muted':'#68717c','rule':'#c7ccd2','blue':'#174fb8',
            'blue_text':'#eef3ff','gold':'#ffbd3f','gold_edge':'#b6770d','white':'#ffffff'}
    if grayscale:
        def gray(value):
            channels=[int(value[i:i+2],16)/255 for i in (1,3,5)]
            linear=[v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4 for v in channels]
            y=sum(a*b for a,b in zip(linear,(.2126,.7152,.0722)))
            v=12.92*y if y<=.0031308 else 1.055*y**(1/2.4)-.055
            return '#'+('%02x'%round(255*v))*3
        colors={k:gray(v) for k,v in colors.items()}
    c=colors
    s=[f'''<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="860" viewBox="0 0 1440 860" role="img" aria-labelledby="title desc">
<title id="title">Agent Lifelong SLAM: focused architecture overview</title>
<desc id="desc">Five core boxes show an agent requesting an action, a trusted host runtime deciding whether to execute, navigation returning a native result, and durable place memory retained across map versions. The central blue runtime and amber memory form the only saturated focus. Implementation details are in a separate diagram.</desc>
<defs>
 <marker id="request" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="11" markerHeight="11" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{c['ink']}"/></marker>
 <marker id="context" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{c['muted']}"/></marker>
</defs>
<rect width="1440" height="860" fill="white"/>
<style>text{{font-family:Arial,Helvetica,sans-serif}}</style>''']
    def text(x,y,value,size=17,fill=None,weight=400,anchor='start',spacing=None):
        extra=f' letter-spacing="{spacing}"' if spacing else ''
        s.append(f'<text x="{x}" y="{y}" fill="{fill or c["ink"]}" font-size="{size}" font-weight="{weight}" text-anchor="{anchor}"{extra}>{escape(value)}</text>')
    def rect(x,y,w,h,fill='white',stroke=None,width=1.2,rx=3,dash=None):
        extra=f' stroke-dasharray="{dash}"' if dash else ''
        s.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke or c["rule"]}" stroke-width="{width}"{extra}/>')
    def path(d,main=False,both=False,dashed=False):
        marker='request' if main else 'context'
        extra=(f' marker-start="url(#{marker})"' if both else '')+(' stroke-dasharray="5 5"' if dashed else '')
        s.append(f'<path d="{d}" fill="none" stroke="{c["ink"] if main else c["muted"]}" stroke-width="{3 if main else 1.5}" stroke-linejoin="round" marker-end="url(#{marker})"{extra}/>')
    def group(name):s.append(f'<g id="node-{name}" data-node="{name}">')
    def end():s.append('</g>')

    text(54,52,'Agent Lifelong SLAM',29,weight=700)
    text(56,85,'Stable places and reports across agent sessions and map versions.',17,c['muted'])
    text(1384,51,'ARCHITECTURE OVERVIEW',11,c['muted'],700,'end',1.5)
    s.append(f'<line x1="54" y1="111" x2="1386" y2="111" stroke="{c["rule"]}"/>')
    # The central system is the visual focus. All peripheral boxes are neutral.
    rect(430,233,580,526,c['white'],c['rule'],1.2,4,'6 5')
    rect(828,221,165,24,c['white'],c['rule'],1,2)
    text(910,237,'TRUSTED HOST',11,c['muted'],700,'middle',1.2)

    path('M375 355H470',main=True)
    text(421,338,'MCP',12,c['muted'],anchor='middle')
    path('M970 355H1065',main=True)
    text(1018,338,'accepted action',11,c['muted'],anchor='middle')
    path('M1225 425V480H940V440')
    text(1120,466,'native result',12,c['muted'],anchor='middle')
    path('M720 440V555',main=True,both=True)
    text(739,492,'read / commit',13,c['muted'])
    path('M375 639H405V408H470')
    text(392,558,'map context',12,c['muted'],anchor='end')
    path('M720 199V270')
    group('USER')
    text(720,163,'User approval',15,weight=700,anchor='middle')
    text(720,187,'Current turn only',13,c['muted'],anchor='middle')
    end()

    group('AGENT')
    rect(55,285,320,140)
    text(77,322,'Agent client',25,weight=700)
    text(77,359,'Codex / DeepSeek Harness',17,c['muted'])
    text(77,389,'Natural-language requests',16,c['muted'])
    end()

    group('RUNTIME')
    rect(470,270,500,170,c['blue'],c['blue'],1,3)
    text(496,300,'CONTROL AUTHORITY',11,c['blue_text'],700,spacing=1.3)
    text(496,341,'Trusted runtime',31,c['white'],700)
    text(496,377,'Robot Capability API + Gateway',18,c['blue_text'])
    text(496,410,'Authorize · execute · reconcile',18,c['blue_text'])
    end()

    group('EXEC')
    rect(1065,285,320,140)
    text(1087,322,'Navigation / execution',23,weight=700)
    text(1087,359,'Nav2 + Gazebo · simulation',17,c['muted'])
    text(1087,389,'Quadruped bridge: planned',14,c['muted'])
    end()

    # Only the retained business memory receives the contrasting warm fill.
    s.append(f'<line x1="54" y1="520" x2="1386" y2="520" stroke="{c["rule"]}"/>')
    rect(54,507,185,26,c['white'],c['white'],0,0)
    text(56,525,'PERSISTENT STATE',11,c['muted'],700,spacing=1.4)
    group('MEMORY')
    rect(450,555,540,165,c['gold'],c['gold_edge'],1.4,3)
    text(477,585,'REMEMBER ACROSS CHANGE',11,weight=700,spacing=1.4)
    text(477,626,'Lifelong place memory',32,weight=700)
    text(477,661,'Evergreen egs / M0 · linked task ledger',18)
    text(477,695,'Place IDs · original reports · task outcomes',17)
    end()
    text(720,746,'Same place ID · updated binding · retained report',15,c['ink'],600,'middle')

    group('MAPS')
    rect(55,575,320,128)
    text(77,611,'Map versions',23,weight=700)
    text(77,644,'RTAB-Map / snapshots',17,c['muted'])
    text(77,674,'Reviewed rebinding',16,c['muted'])
    end()

    s.append(f'<line x1="54" y1="788" x2="1386" y2="788" stroke="{c["rule"]}"/>')
    text(56,819,'IMPLEMENTATION',11,c['muted'],700,spacing=1.3)
    text(248,819,'Workbench + Runner · SQLite / outbox · map review · execution adapter',15,c['muted'])
    text(1384,843,'Detailed implementation diagram linked in the README',11,c['muted'],anchor='end')
    s.append('</svg>')
    return '\n'.join(s)

def sources():
    dot=['digraph AgentLifelongOverview {','graph [rankdir=LR,fontname="Arial"];',
         'node [shape=box,style="rounded,filled",fillcolor="white",fontname="Arial",color="#aeb7c1"];']
    mmd=['flowchart LR']
    for node,label in NODES.items():
        dot.append(f'{node} [label="{label}"];');mmd.append(f'  {node}["{label}"]')
    for a,b,kind in EDGES:
        bidir=kind=='read_commit'
        dot.append(f'{a} -> {b} [label="{kind.replace("_"," ")}"'+(',dir=both' if bidir else '')+'];')
        arrow='<-->' if bidir else '-->'
        mmd.append(f'  {a} {arrow}|{kind.replace("_"," ")}| {b}')
    dot+=['RUNTIME [fillcolor="#174fb8",fontcolor="white",color="#174fb8"];',
          'MEMORY [fillcolor="#ffbd3f",color="#b6770d",penwidth=2];','}']
    mmd+=['  style RUNTIME fill:#174fb8,color:#ffffff,stroke:#174fb8',
          '  style MEMORY fill:#ffbd3f,color:#19232d,stroke:#b6770d,stroke-width:2px']
    return '\n'.join(dot)+'\n','\n'.join(mmd)+'\n'

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=Path(__file__).resolve().parent)
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    for name,content in (('architecture.svg',render()),('architecture.grayscale.svg',render(True)),
                         *zip(('architecture.dot','architecture.mmd'),sources())):
        (args.output/name).write_text(content,encoding='utf-8',newline='\n')
    print('Rendered focused overview and matching editable logical sources.')

if __name__=='__main__':main()
