# ruff: noqa
"""戸口の突き合わせ（範囲の中と外を両方持つストア X に戸口越し ↔ 範囲の中だけのストア Y に直に）の作り物。

検査役が作った問いの集まり（outer_door_queries.py）と合わせて使う。"""
import asyncio, json, re
from tests.test_outer_door import (seed_outer, EX, VG, KEY, DID, BUILT, BUILT_SUBJECT, DRAFT, RECORDS, TMP, SYNCED, OLD_VG, RETRACTED_VG, RETRACTED_ID, UNPUB_ID)
from asterism import substrate
from asterism.store_role import STORE_ROLE_GRAPH, STORE_ROLE_PREDICATE, STORE_SUBJECT
from asterism_api import outer_door
from asterism_api.outer_door import DoorSettings, OuterDoor, register_outer_door
import httpx
from fastapi import FastAPI

# ---- graphs -----------------------------------------------------------
DID2="dataset-dddddddd"
VG2=substrate.versioned_graph_iri(DID2,3)
KEY2=substrate.canonical_graph_iri(DID2)
HUB=substrate.CANONICAL_GRAPH_BASE+"crosswalk"
ALIGN=substrate.ALIGNMENT_GRAPH
ONT1=substrate.ontology_graph_iri(DID); META1=substrate.meta_graph_iri(DID); MOV1=substrate.moved_graph_iri(DID)
ONT2=substrate.ontology_graph_iri(DID2); META2=substrate.meta_graph_iri(DID2)
SHARED=substrate.SHARED_VOCAB_GRAPH; REL=substrate.RELATION_CATALOG_GRAPH; OPS=substrate.OPERATION_CATALOG_GRAPH; SRC=substrate.SOURCE_CATALOG_GRAPH
UNFLAG_ID="dataset-eeeeeeee"; UNFLAG_VG=substrate.versioned_graph_iri(UNFLAG_ID,1)
RETRACT_META=substrate.meta_graph_iri(RETRACTED_ID)
ALIGN_OLD=substrate.CANONICAL_GRAPH_BASE+"crosswalk/old-perspective-x"  # hub name? maybe in scope
CTRL=substrate.CONTROL_GRAPH_IRI

def e(x): return f"<{EX}{x}>"
def lit(s): return '"'+s+'"'
def trip(s,p,o): return f"{s} {p} {o} ."

# in-scope data: graph -> ntriples-ish (turtle-safe lines using full IRIs)
def gdata(tag, base, n=4):
    out=[]
    for i in range(1,n+1):
        s=e(f"{base}/{i}")
        out.append(trip(s,e("name"),lit(f"{tag} name {i}")))
        out.append(trip(s,e("value"),str(i*10+len(tag))))
        out.append(trip(s,e("kind"),e("Thing") if i%2 else e("Other")))
        out.append(trip(s,e("tag"),lit(f"{tag}")))
        if i>1: out.append(trip(s,e("link"),e(f"{base}/{i-1}")))
    return "\n".join(out)

IN={}   # graph -> data (in scope by design)
IN[VG]=gdata("IN-A1","public")+"\n"+trip(e("public/1"),e("shared"),lit("IN-shared-A"))
IN[VG2]=gdata("IN-D3","public2")+"\n"+trip(e("public/1"),e("shared"),lit("IN-shared-D"))
IN[HUB]=trip(e("public/1"),e("sameAs"),e("public2/1"))+"\n"+trip(e("public/1"),e("name"),lit("IN-hub name"))
IN[ALIGN]=trip(e("public/2"),e("sameAs"),e("public2/2"))
IN[ONT1]=trip(e("Thing"),"<http://www.w3.org/2000/01/rdf-schema#label>",lit("IN-Thing"))+"\n"+trip(e("Thing"),e("value"),"7")
IN[META1]=trip(KEY and f"<{KEY}>",e("desc"),lit("IN-meta A"))
IN[MOV1]=trip(e("old/1"),"<http://purl.org/dc/terms/isReplacedBy>",e("public/1"))
IN[ONT2]=trip(e("Other"),"<http://www.w3.org/2000/01/rdf-schema#label>",lit("IN-Other"))
IN[META2]=trip(f"<{KEY2}>",e("desc"),lit("IN-meta D"))
IN[SHARED]=trip(e("term"),"<http://www.w3.org/2000/01/rdf-schema#label>",lit("IN-shared term"))
IN[REL]=trip(e("rel"),e("name"),lit("IN-relation"))
IN[OPS]=trip(e("op"),e("name"),lit("IN-operation"))
IN[SRC]=trip(e("src"),e("name"),lit("IN-source"))

OUT={}  # out-of-scope graph -> data; marker OUT-
def odata(tag):
    return "\n".join([
      trip(e("public/1"),e("name"),lit(f"OUT-{tag} name")),
      trip(e("public/1"),e("extra"),lit(f"OUT-{tag} extra")),
      trip(e("public/1"),e("link"),e(f"OUT-{tag}/target")),
      trip(e(f"OUT-{tag}/s"),e("name"),lit(f"OUT-{tag} own")),
      trip(e(f"OUT-{tag}/s"),e("value"),"999"),
      trip(e(f"OUT-{tag}/s"),e("kind"),e("Thing")),
      trip(e("Thing"),e("value"),"666"),
    ])
OUT[OLD_VG]=odata("oldver"); OUT[RETRACTED_VG]=odata("retracted"); OUT[substrate.ontology_graph_iri(RETRACTED_ID)]=odata("retonto")
OUT[substrate.meta_graph_iri(UNPUB_ID)]=odata("unpubmeta"); OUT[DRAFT]=odata("draft"); OUT[RECORDS]=odata("records")
OUT[TMP]=odata("tmp"); OUT[SYNCED]=odata("synced"); OUT[UNFLAG_VG]=odata("unflagged"); OUT[RETRACT_META]=odata("retmeta")
OUT["https://x.example/graph/foreign"]=odata("foreign")
OUT_DEFAULT=odata("defaultgraph")

DEFAULT_IN=[VG,VG2,HUB,ALIGN]
NAMED_IN=[VG,VG2,HUB,ALIGN,ONT1,META1,MOV1,ONT2,META2,SHARED,REL,OPS,SRC]

def _ins(g,body): return f"INSERT DATA {{ GRAPH <{g}> {{ {body} }} }}"
def seed_x(x):
    ups=[]
    for g,d in IN.items(): ups.append(_ins(g,d))
    for g,d in OUT.items(): ups.append(_ins(g,d))
    ups.append(f"INSERT DATA {{ {OUT_DEFAULT} }}")
    # flags
    ups.append(_ins(CTRL, f'<{KEY}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . <{KEY}> <{substrate.LIVE_GRAPH_PREDICATE}> <{VG}> . '
                          f'<{KEY2}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . <{KEY2}> <{substrate.LIVE_GRAPH_PREDICATE}> <{VG2}> . '
                          f'<{ALIGN}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
                          f'<{substrate.canonical_graph_iri(UNFLAG_ID)}> <{substrate.STATUS_PREDICATE}> "draft" . <{substrate.canonical_graph_iri(UNFLAG_ID)}> <{substrate.LIVE_GRAPH_PREDICATE}> <{UNFLAG_VG}>'))
    ups.append(_ins(STORE_ROLE_GRAPH, f'<{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "outer"'))
    ups.append(_ins(BUILT, f'<{BUILT_SUBJECT}> <{outer_door._BUILT_AT}> "2026-12-01T00:00:00Z"'))
    for u in ups: x.update(u)

def load_y(y, default, named):
    y.update("CLEAR ALL")
    ups=[]
    for g in named:
        if g in IN: ups.append(_ins(g,IN[g]))
    d="\n".join(IN[g] for g in default if g in IN)
    if d.strip(): ups.append(f"INSERT DATA {{ {d} }}")
    for u in ups: y.update(u)

# ---- recording transport ------------------------------------------------
class Rec(httpx.AsyncBaseTransport):
    def __init__(self, url):
        self.inner=httpx.AsyncHTTPTransport()
        self.sent=[]   # non-view queries
        self.views=0
    async def handle_async_request(self, request):
        body=request.content.decode()
        if "SELECT ?k ?a ?b" in body: self.views+=1
        else: self.sent.append(body)
        return await self.inner.handle_async_request(request)

def make_door(x_url):
    rec=Rec(x_url)
    client=httpx.AsyncClient(base_url=x_url, transport=rec, timeout=70)
    app=FastAPI()
    door=OuterDoor(DoorSettings(outer_url=x_url), client=client)
    app.state.outer_door=door
    register_outer_door(app)
    ac=httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://door")
    return app, door, rec, ac

async def ydirect(y, text, kind):
    acc = "application/n-triples" if kind in("construct","describe") else "application/sparql-results+json"
    async with httpx.AsyncClient(timeout=60) as c:
        r=await c.post(y.url+"/query", content=text.encode(), headers={"Content-Type":"application/sparql-query","Accept":acc})
    return r

def kind_of(text):
    t=re.sub(r"#[^\n]*","",text)
    m=re.search(r"\b(SELECT|ASK|CONSTRUCT|DESCRIBE)\b",t,re.I)
    return m.group(1).lower() if m else "select"

def norm(kind, r):
    if r.status_code!=200: return ("ERR",r.status_code)
    if kind in ("construct","describe"):
        lines=sorted(set(l.strip() for l in r.text.splitlines() if l.strip()))
        return ("T",tuple(lines))
    j=r.json()
    if "boolean" in j: return ("B",j["boolean"])
    vars_=j["head"]["vars"]
    rows=[tuple((k,b[k]["type"],b[k]["value"],b[k].get("datatype"),b[k].get("xml:lang")) for k in sorted(b)) for b in j["results"]["bindings"]]
    return ("S",tuple(vars_),tuple(rows))
def norm_sorted(n):
    if n[0]=="S": return ("S",tuple(sorted(n[1])),tuple(sorted(n[2])))
    return n
