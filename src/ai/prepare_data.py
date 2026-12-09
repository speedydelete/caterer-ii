
import random
from datasets import load_dataset


# Target text sizes (in characters; ~4 chars ≈ 1 token)
TINYSTORIES_TARGET_CHARS = 2_000_000_000   # ~2.0 GB (~500M tokens)
FINEWEB_TARGET_CHARS     = 4_500_000_000   # ~4.5 GB (~1.1B tokens)
REPLAY_MAX_DOCS          = 15_000          # ~10 MB anchor file for the VPS


def clean_line(text: str) -> str:
    return " ".join(text.strip().split())

def build_datasets():
    docs = []

    # 1. TinyStories (clean English grammar & narrative flow)
    print("Downloading TinyStories...")
    ts = load_dataset("roneneldan/TinyStories", split="train", streaming=True)
    chars = 0
    for row in ts:
        line = clean_line(row["text"])
        if line:
            docs.append(line + " <|endoftext|>")
            chars += len(line)
            if chars >= TINYSTORIES_TARGET_CHARS:
                break
    print(f"Collected {chars / 1e9:.2f} GB from TinyStories")

    # 2. FineWeb-Edu sample-10BT (broad vocabulary & facts)
    print("Streaming FineWeb-Edu (sample-10BT)...")
    fw = load_dataset("HuggingFaceFW/fineweb-edu", name="sample-10BT", split="train", streaming=True)
    chars = 0
    for row in fw:
        line = clean_line(row["text"])
        if len(line) > 200:
            docs.append(line + " <|endoftext|>")
            chars += len(line)
            if chars >= FINEWEB_TARGET_CHARS:
                break
    print(f"Collected {chars / 1e9:.2f} GB from FineWeb-Edu")

    # Shuffle so the model sees mixed grammar + facts every step
    print("Shuffling and writing pretrain_corpus.txt...")
    random.seed(42)
    random.shuffle(docs)
    with open("pretrain_corpus.txt", "w", encoding="utf-8") as f:
        for d in docs:
            f.write(d + "\n")

    # 3. DailyDialog (multi-turn <|user|> / <|bot|> conversational format)
    print("Downloading DailyDialog...")
    dd = load_dataset("ConvLab/dailydialog", split="train")
    chat_lines = []
    for row in dd:
        formatted_turns = []
        for turn in row["turns"]:
            role = "<|user|>" if turn["speaker"] == "user" else "<|bot|>"
            utt = clean_line(turn["utterance"])
            if utt:
                formatted_turns.append(f"{role} {utt}")
        if len(formatted_turns) >= 2:
            chat_lines.append(" ".join(formatted_turns) + " <|endoftext|>")

    with open("chat_finetune.txt", "w", encoding="utf-8") as f:
        for c in chat_lines:
            f.write(c + "\n")

    # 4. Create replay_sample.txt (mix of base English + clean dialogue for VPS)
    replay = docs[:REPLAY_MAX_DOCS] + (chat_lines * 3)
    random.shuffle(replay)
    with open("replay_sample.txt", "w", encoding="utf-8") as f:
        for r in replay:
            f.write(r + "\n")

    print("Done! Created pretrain_corpus.txt, chat_finetune.txt, and replay_sample.txt")

if __name__ == "__main__":
    build_datasets()
