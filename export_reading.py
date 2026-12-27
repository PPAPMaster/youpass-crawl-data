"""Merge captured YouPass quiz JSON into one structured Reading file per quiz."""
import argparse
import json
import re
from pathlib import Path


def export(source, destination):
    source, destination = Path(source), Path(destination)
    if not source.is_dir():
        raise FileNotFoundError(source)
    grouped = {}
    for file in sorted(source.glob("*.json")):
        try:
            wrapper = json.loads(file.read_text(encoding="utf-8"))
            response = wrapper.get("data", {})
            quiz = response.get("data") if isinstance(response, dict) else None
            if not isinstance(quiz, dict) or not isinstance(quiz.get("parts"), list) or quiz.get("id") is None:
                continue
            grouped.setdefault(str(quiz["id"]), []).append((quiz, file.name))
        except (ValueError, UnicodeError) as error:
            print(f"[SKIP] {file.name}: {error}")
    destination.mkdir(parents=True, exist_ok=True)
    for quiz_id, versions in sorted(grouped.items()):
        def score(q):
            questions = [item for part in q.get("parts", []) for group in part.get("question_sets", []) for item in group.get("questions", [])]
            return (len(questions), sum(bool(x.get("explain")) for x in questions), sum(bool(x.get("correct_answer") or x.get("correct_answers")) for x in questions))
        quiz = json.loads(json.dumps(max(versions, key=lambda v: score(v[0]))[0]))
        missing = []
        parts = []
        for part in quiz["parts"]:
            vocabulary = {}
            for other, _ in versions:
                for p in other["parts"]:
                    if p.get("id") == part.get("id"):
                        for word in p.get("vocabs") or []:
                            vocabulary[str(word.get("id", word.get("value")))] = word
            groups = []
            for group in part.get("question_sets") or []:
                questions = []
                for question in group.get("questions") or []:
                    selected = {k: question.get(k) for k in ("id", "order", "sort", "question_type", "title", "content", "text", "options", "correct_answer", "correct_answers", "explain", "locate_info", "instruction")}
                    if not (question.get("correct_answer") or question.get("correct_answers")):
                        missing.append(f"Question {question.get('id')}: answer")
                    if not question.get("explain"):
                        missing.append(f"Question {question.get('id')}: explanation")
                    questions.append(selected)
                groups.append({k: group.get(k) for k in ("id", "title", "description", "question_type", "content", "options")} | {"questions": questions})
            if not part.get("content"):
                missing.append(f"Part {part.get('id')}: passage")
            parts.append({"id": part.get("id"), "title": part.get("title"), "passage": part.get("passage"), "content_html": part.get("content"), "question_sets": groups, "vocabulary": list(vocabulary.values())})
        result = {"quiz_id": quiz["id"], "title": quiz.get("title"), "source_files": [name for _, name in versions], "question_count": sum(len(g["questions"]) for p in parts for g in p["question_sets"]), "parts": parts, "validation": {"missing_fields": missing, "answers_and_explanations_complete": not any("answer" in x or "explanation" in x for x in missing)}}
        safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", quiz_id)
        output = destination / f"reading_{safe_id}.json"
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[EXPORTED] {output.name}: {result['question_count']} questions, {len(missing)} missing fields")
    if not grouped:
        print("[NO QUIZZES] No complete quiz API responses found.")
    return len(grouped)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="captured_data")
    parser.add_argument("--output", default="exported_reading")
    args = parser.parse_args()
    export(args.input, args.output)
