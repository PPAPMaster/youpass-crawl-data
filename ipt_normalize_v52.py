"""Offline IPT normalization. Only process material you are authorized to use."""
import argparse
import json
import re
import hashlib
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "ipt_full_tests_data"
STAMP = re.compile(r"\{(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})\}")
MARK = re.compile(r"\[Q(\d+)(?::[^\]]*)?\]", re.I)

class Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
    def handle_data(self, data):
        self.chunks.append(data)
    def handle_starttag(self, tag, attrs):
        if tag in ("p","br","li","tr","h3"):
            self.chunks.append("\n")
def plain(html):
    p = Plain()
    p.feed(html or "")
    return "".join(p.chunks)

def seconds(t):
    h,m,s = t.replace(",",".").split(":")
    return int(h)*3600+int(m)*60+float(s)

def matching_embedded(g, n, passage):
    m = g.get("matchingQuestion") or {}
    layout = m.get("layoutType")
    if layout not in ("heading", "summary"):
        return [], "unresolved"
    field = passage.get("passage_content") if layout == "heading" else m.get("summaryText")
    def canonical(s):
        return " ".join(plain(s).split()).casefold()
    options = {}
    for o in m.get("answerOptions") or []:
        raw = plain(o.get("optionText")).strip()
        match = re.match(r"^([ivxlcdm]+|[A-Z])(?:[.\s]+)", raw)
        if not match:
            return [], "unresolved"
        options[canonical(raw)] = match.group(1)
    vals = re.findall(r"\{([^{}]+)\}", plain(field))
    if len(vals) != n or not all(canonical(v) in options for v in vals):
        return [], "unresolved"
    return [options[canonical(v)] for v in vals], "matching_" + layout + "_braces"

def group_answers(g, n, passage=None):
    embedded, source = matching_embedded(g, n, passage or {})
    if embedded:
        return embedded, source
    kinds = g.get("type") or []
    if "fillup" in kinds:
        vals = re.findall(r"\{([^{}]+)\}", plain(g.get("question")))
        if len(vals)==n and all(v.strip() and not STAMP.fullmatch("{"+v+"}") for v in vals):
            return [v.strip() for v in vals], "question_braces"
    rows = g.get("list_of_questions") or []
    if len(rows)==n:
        vals = []
        for row in rows:
            c = row.get("correct")
            opts = row.get("options") or []
            if type(c) is int and 0<=c<len(opts):
                option = opts[c]
                label = plain(option.get("content") if isinstance(option, dict) else option).strip().upper()
                vals.append(label if label in ("TRUE","FALSE","NOT GIVEN","YES","NO") else chr(65+c))
            elif isinstance(c,str) and c.strip():
                vals.append(c)
            else:
                break
        if len(vals)==n:
            return vals,"structured_questions"
    for field,items,key in [("matrixQuestion","matrixItems","correctCategoryLetter"),("matchingQuestion","matchingItems","correctAnswer")]:
        rows = (g.get(field) or {}).get(items) or []
        if len(rows)==n and all(isinstance(r.get(key),str) and r[key].strip() for r in rows):
            return [r[key] for r in rows],field
    opts = g.get("list_of_options") or []
    if opts and all(type(o.get("correct")) is bool for o in opts):
        vals = [chr(65+i) for i,o in enumerate(opts) if o["correct"]]
        if len(vals)==n:
            return vals,"unordered_choices"
    return [],"unresolved"

def normalize(data):
    post = data["post"]
    answers, parts, covered = {}, [], []
    for i,p in enumerate(post["quizFields"]["passages"],1):
        explanations, seen, marks, cues = [], set(), set(), []
        for g in p["questions"]:
            nums = [int(x) for x in re.findall(r"\d+",g["title"])]
            if not nums or len(nums)>2:
                raise ValueError("Unrecognized question range")
            a,b = nums[0],nums[-1]
            if not 1<=a<=b<=40 or any(q in covered for q in range(a,b+1)):
                raise ValueError("Invalid or overlapping range")
            covered.extend(range(a,b+1))
            vals,source = group_answers(g,b-a+1,p)
            for q,v in zip(range(a,b+1),vals):
                answers[str(q)] = {"value":v,"source":source}
            for e in g.get("explanations") or []:
                content = e.get("content") or ""
                if not content or content in seen:
                    continue
                seen.add(content)
                explanations.append({"content":content,"translation":e.get("translation")})
                txt = plain(content)
                marks.update(int(x) for x in MARK.findall(txt))
                stamps = list(STAMP.finditer(txt))
                for j,m in enumerate(stamps):
                    start,end = map(seconds,m.groups())
                    if end>start:
                        cues.append({"start":start,"end":end,"text":txt[m.end():stamps[j+1].start() if j+1<len(stamps) else len(txt)].strip()})
        parts.append({"part":i,"source_audio_start":p.get("audio_start"),"source_audio_end":p.get("audio_end"),"explanations":explanations,"question_annotations":sorted(marks),"timestamp_candidates":cues})
    if sorted(covered)!=list(range(1,41)):
        raise ValueError("Incomplete question coverage")
    return {"slug":post["slug"],"skill":data["skill"],"answers":answers,"parts":parts,"missing_answers":[q for q in range(1,41) if str(q) not in answers],"question_count":40,"audio_sync_verified":False}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--authorized",action="store_true",required=True)
    ap.add_argument("--root",type=Path,default=ROOT)
    args=ap.parse_args()
    dest=args.root/"normalized_v52"
    dest.mkdir(parents=True,exist_ok=True)
    for skill in ("reading","listening"):
        for path in sorted((args.root/skill).glob("*.json")):
            try:
                raw=path.read_bytes()
                data=json.loads(raw)
                review=args.root/"reviews"/path.name
                if review.exists():
                    candidate=json.loads(review.read_bytes())
                    if candidate["post"]["id"]!=data["post"]["id"]:
                        raise ValueError("Review ID mismatch")
                    raw=review.read_bytes()
                    data=candidate
                result=normalize(data)
                if result["slug"]!=path.stem or result["skill"]!=skill:
                    raise ValueError("Record mismatch")
                result["source_sha256"]=hashlib.sha256(raw).hexdigest()
                target=dest/path.name
                if target.exists():
                    print("[EXISTING]",path.stem)
                    continue
                with target.open("x",encoding="utf-8") as f:
                    json.dump(result,f,ensure_ascii=False,indent=2)
                print("[NORMALIZED]",path.stem,"answers",len(result["answers"]),"/40","missing",result["missing_answers"],"timestamp candidates",sum(len(p["timestamp_candidates"]) for p in result["parts"]))
            except Exception as e:
                print("[FAILED]",path.stem,type(e).__name__,str(e)[:120])
if __name__=="__main__":
    main()
