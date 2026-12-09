
import argparse
import math
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from tokenizers import Tokenizer, decoders, models, pre_tokenizers, trainers


SPECIAL_TOKENS = ['<|pad|>', '<|endoftext|>', '<|user|>', '<|bot|>']


@dataclass
class ModelConfig:
    vocab_size: int = 8192
    d_model: int = 768
    n_layers: int = 8
    n_heads: int = 12
    d_ff: int = 2048
    max_seq_len: int = 512
    dropout: float = 0.05


class RMSNorm(nn.Module):

    def __init__(self, dim: int, eps: float = 1e-6):
        super().__init__()
        self.eps = eps
        self.weight = nn.Parameter(torch.ones(dim))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        norm = x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps)
        return norm * self.weight

def precompute_rope(head_dim: int, max_seq_len: int, theta: float = 10000.0):
    freqs = 1.0 / (theta ** (torch.arange(0, head_dim, 2).float() / head_dim))
    t = torch.arange(max_seq_len).float()
    freqs = torch.outer(t, freqs)
    return torch.cos(freqs), torch.sin(freqs)

def apply_rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    seq_len = x.size(2)
    cos = cos[:seq_len].unsqueeze(0).unsqueeze(0)
    sin = sin[:seq_len].unsqueeze(0).unsqueeze(0)
    x1, x2 = x[..., 0::2], x[..., 1::2]
    out1 = x1 * cos - x2 * sin
    out2 = x1 * sin + x2 * cos
    return torch.stack((out1, out2), dim=-1).flatten(-2)


class CausalSelfAttention(nn.Module):

    def __init__(self, cfg: ModelConfig):
        super().__init__()
        assert cfg.d_model % cfg.n_heads == 0
        self.n_heads = cfg.n_heads
        self.head_dim = cfg.d_model // cfg.n_heads
        self.dropout = cfg.dropout

        self.wqkv = nn.Linear(cfg.d_model, 3 * cfg.d_model, bias=False)
        self.wo = nn.Linear(cfg.d_model, cfg.d_model, bias=False)

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        B, T, C = x.shape
        qkv = self.wqkv(x).view(B, T, 3, self.n_heads, self.head_dim)
        q, k, v = qkv.unbind(dim=2)
        q = q.transpose(1, 2)  # (B, n_heads, T, head_dim)
        k = k.transpose(1, 2)
        v = v.transpose(1, 2)

        q = apply_rope(q, cos, sin)
        k = apply_rope(k, cos, sin)

        out = F.scaled_dot_product_attention(
            q, k, v,
            dropout_p=self.dropout if self.training else 0.0,
            is_causal=True,
        )
        out = out.transpose(1, 2).contiguous().view(B, T, C)
        return self.wo(out)


class SwiGLU(nn.Module):

    def __init__(self, d_model: int, d_ff: int):
        super().__init__()
        self.w1 = nn.Linear(d_model, d_ff, bias=False)
        self.w2 = nn.Linear(d_ff, d_model, bias=False)
        self.w3 = nn.Linear(d_model, d_ff, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.w2(F.silu(self.w1(x)) * self.w3(x))


class TransformerBlock(nn.Module):

    def __init__(self, cfg: ModelConfig):
        super().__init__()
        self.norm1 = RMSNorm(cfg.d_model)
        self.attn = CausalSelfAttention(cfg)
        self.norm2 = RMSNorm(cfg.d_model)
        self.mlp = SwiGLU(cfg.d_model, cfg.d_ff)
        self.drop = nn.Dropout(cfg.dropout)

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        x = x + self.drop(self.attn(self.norm1(x), cos, sin))
        x = x + self.drop(self.mlp(self.norm2(x)))
        return x


class TinyTransformer(nn.Module):

    def __init__(self, cfg: ModelConfig):
        super().__init__()
        self.cfg = cfg
        self.tok_emb = nn.Embedding(cfg.vocab_size, cfg.d_model)
        self.drop = nn.Dropout(cfg.dropout)
        self.blocks = nn.ModuleList([TransformerBlock(cfg) for _ in range(cfg.n_layers)])
        self.norm_f = RMSNorm(cfg.d_model)
        self.lm_head = nn.Linear(cfg.d_model, cfg.vocab_size, bias=False)

        # Weight tying cuts parameters and speeds up both GPU and CPU math
        self.lm_head.weight = self.tok_emb.weight

        cos, sin = precompute_rope(cfg.d_model // cfg.n_heads, cfg.max_seq_len)
        self.register_buffer('rope_cos', cos, persistent=False)
        self.register_buffer('rope_sin', sin, persistent=False)

        self.apply(self._init_weights)
        for name, p in self.named_parameters():
            if name.endswith('wo.weight') or name.endswith('w2.weight'):
                nn.init.normal_(p, mean=0.0, std=0.02 / math.sqrt(2 * cfg.n_layers))

    def _init_weights(self, module: nn.Module):
        if isinstance(module, (nn.Linear, nn.Embedding)):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)

    def forward(self, idx: torch.Tensor, targets: torch.Tensor = None):
        B, T = idx.shape
        x = self.drop(self.tok_emb(idx))
        for block in self.blocks:
            x = block(x, self.rope_cos, self.rope_sin)
        logits = self.lm_head(self.norm_f(x))

        loss = None
        if targets is not None:
            loss = F.cross_entropy(logits.view(-1, logits.size(-1)), targets.view(-1))
        return logits, loss

    @torch.no_grad()
    def generate(
        self,
        idx: torch.Tensor,
        max_new_tokens: int = 80,
        temperature: float = 0.8,
        top_k: int = 40,
        stop_ids: set = None,
    ) -> torch.Tensor:
        self.eval()
        stop_ids = stop_ids or set()
        for _ in range(max_new_tokens):
            idx_cond = idx[:, -self.cfg.max_seq_len:]
            logits, _ = self(idx_cond)
            logits = logits[:, -1, :]

            if temperature <= 0:
                next_id = torch.argmax(logits, dim=-1, keepdim=True)
            else:
                logits = logits / temperature
                if top_k > 0:
                    v, _ = torch.topk(logits, min(top_k, logits.size(-1)))
                    logits[logits < v[:, [-1]]] = -float('inf')
                probs = F.softmax(logits, dim=-1)
                next_id = torch.multinomial(probs, num_samples=1)

            if next_id.item() in stop_ids:
                break
            idx = torch.cat((idx, next_id), dim=1)
        return idx


# ---------------- Tokenizer & Data Utilities ----------------

def get_or_train_tokenizer(tok_path: Path, corpus_path: Path, vocab_size: int) -> Tokenizer:
    if tok_path.exists():
        return Tokenizer.from_file(str(tok_path))
    print(f'Training Byte-Level BPE tokenizer (vocab={vocab_size}) on {corpus_path}...')
    tokenizer = Tokenizer(models.BPE())
    tokenizer.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    tokenizer.decoder = decoders.ByteLevel()
    trainer = trainers.BpeTrainer(vocab_size=vocab_size, special_tokens=SPECIAL_TOKENS)
    tokenizer.train([str(corpus_path)], trainer)
    tokenizer.save(str(tok_path))
    return tokenizer

def encode_file(txt_path: Path, tokenizer: Tokenizer) -> np.memmap:
    bin_path = txt_path.with_suffix(".bin")
    if not bin_path.exists() or bin_path.stat().st_mtime < txt_path.stat().st_mtime:
        print(f"Tokenizing {txt_path} -> {bin_path} (one-time disk cache)...")
        with open(txt_path, "r", encoding="utf-8", errors="ignore") as f_in, open(bin_path, "wb") as f_out:
            batch_lines = []
            for line in f_in:
                batch_lines.append(line)
                if len(batch_lines) >= 2000:
                    encoded = tokenizer.encode_batch(batch_lines)
                    ids = [tok_id for enc in encoded for tok_id in enc.ids]
                    np.asarray(ids, dtype=np.uint16).tofile(f_out)
                    batch_lines.clear()
            if batch_lines:
                encoded = tokenizer.encode_batch(batch_lines)
                ids = [tok_id for enc in encoded for tok_id in enc.ids]
                np.asarray(ids, dtype=np.uint16).tofile(f_out)

    return np.memmap(bin_path, dtype=np.uint16, mode="r")

def sample_batch(tokens: np.memmap, batch_size: int, seq_len: int, device: torch.device):
    max_start = len(tokens) - seq_len - 1
    if max_start <= 0:
        raise ValueError(f"Corpus too short ({len(tokens)} tokens) for seq_len={seq_len}.")
    ix = torch.randint(0, max_start, (batch_size,)).tolist()
    x = torch.stack([torch.from_numpy(tokens[i : i + seq_len].astype(np.int64)) for i in ix]).to(device)
    y = torch.stack([torch.from_numpy(tokens[i + 1 : i + seq_len + 1].astype(np.int64)) for i in ix]).to(device)
    return x, y

def resolve_device(requested: str) -> torch.device:
    if requested == 'auto':
        return torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    return torch.device(requested)


# ---------------- CLI Commands ----------------

def cmd_train(args):
    device = resolve_device(args.device)
    if device.type == 'cpu' and args.threads > 0:
        torch.set_num_threads(args.threads)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tok_path = out_dir / 'tokenizer.json'
    ckpt_path = out_dir / 'checkpoint.pt'

    cfg = ModelConfig(vocab_size=args.vocab_size, max_seq_len=args.seq_len)
    tokenizer = get_or_train_tokenizer(tok_path, Path(args.data), cfg.vocab_size)
    tokens = encode_file(Path(args.data), tokenizer)
    print(f'Loaded {len(tokens):,} tokens | Device: {device}')

    model = TinyTransformer(cfg).to(device)
    param_count = sum(p.numel() for p in model.parameters())
    print(f'Initialized TinyTransformer ({param_count / 1e6:.2f}M parameters)')

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.1, betas=(0.9, 0.95))
    use_amp = device.type == 'cuda'
    amp_dtype = torch.bfloat16 if (use_amp and torch.cuda.is_bf16_supported()) else torch.float16
    scaler = torch.amp.GradScaler('cuda', enabled=(use_amp and amp_dtype == torch.float16))

    model.train()
    t0 = time.time()
for step in range(1, args.steps + 1):
        warmup = max(1, int(0.05 * args.steps))
        if step < warmup:
            lr = args.lr * (step / warmup)
        else:
            progress = (step - warmup) / max(1, args.steps - warmup)
            lr = args.lr * (0.1 + 0.9 * 0.5 * (1.0 + math.cos(math.pi * progress)))
        for pg in optimizer.param_groups:
            pg["lr"] = lr

        optimizer.zero_grad(set_to_none=True)
        total_loss = 0.0

        for _ in range(args.grad_accum):
            x, y = sample_batch(tokens, args.batch_size, cfg.max_seq_len, device)
            with torch.amp.autocast(device_type=device.type, dtype=amp_dtype, enabled=use_amp):
                _, loss = model(x, y)
                loss = loss / args.grad_accum
            scaler.scale(loss).backward()
            total_loss += loss.item()

        scaler.unscale_(optimizer)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        scaler.step(optimizer)
        scaler.update()

        if step % args.log_every == 0 or step == 1:
            elapsed = time.time() - t0
            print(f"step {step:5d}/{args.steps} | loss {total_loss:.4f} | lr {lr:.2e} | {elapsed:.1f}s")

        if step % args.save_every == 0 or step == args.steps:
            torch.save({"config": asdict(cfg), "model": model.state_dict()}, ckpt_path)

    print(f'Saved checkpoint to {ckpt_path}')

def cmd_finetune(args):
    device = resolve_device(args.device)
    if device.type == 'cpu' and args.threads > 0:
        torch.set_num_threads(args.threads)

    model_dir = Path(args.model_dir)
    ckpt_path = model_dir / 'checkpoint.pt'
    tokenizer = Tokenizer.from_file(str(model_dir / 'tokenizer.json'))

    ckpt = torch.load(ckpt_path, map_location=device, weights_only=True)
    cfg = ModelConfig(**ckpt['config'])
    model = TinyTransformer(cfg).to(device)
    model.load_state_dict(ckpt['model'])

    # Freeze lower layers so CPU fine-tuning is fast and preserves core English grammar
    for i, block in enumerate(model.blocks):
        if i < args.freeze_layers:
            for p in block.parameters():
                p.requires_grad = False

    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    print(f'Fine-tuning on {device} | Trainable params: {trainable / 1e6:.2f}M (froze {args.freeze_layers}/{cfg.n_layers} blocks)')

    new_tokens = encode_file(Path(args.data), tokenizer)
    replay_tokens = encode_file(Path(args.replay_data), tokenizer) if args.replay_data else None

    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=args.lr,
        weight_decay=0.05,
    )

    model.train()
    for step in range(1, args.steps + 1):
        if replay_tokens is not None and args.replay_ratio > 0:
            n_replay = max(1, int(args.batch_size * args.replay_ratio))
            n_new = max(1, args.batch_size - n_replay)
            x1, y1 = sample_batch(new_tokens, n_new, cfg.max_seq_len, device)
            x2, y2 = sample_batch(replay_tokens, n_replay, cfg.max_seq_len, device)
            x, y = torch.cat([x1, x2], dim=0), torch.cat([y1, y2], dim=0)
        else:
            x, y = sample_batch(new_tokens, args.batch_size, cfg.max_seq_len, device)

        optimizer.zero_grad(set_to_none=True)
        _, loss = model(x, y)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()

        if step % 10 == 0 or step == args.steps:
            print(f'finetune step {step:4d}/{args.steps} | loss {loss.item():.4f}')

    # Atomic save so live inference never reads a half-written file
    tmp_path = model_dir / 'checkpoint.tmp.pt'
    torch.save({'config': asdict(cfg), 'model': model.state_dict()}, tmp_path)
    os.replace(tmp_path, ckpt_path)
    print(f'Updated {ckpt_path}')

def cmd_run(args):
    device = resolve_device(args.device)
    if device.type == 'cpu' and args.threads > 0:
        torch.set_num_threads(args.threads)

    model_dir = Path(args.model_dir)
    tokenizer = Tokenizer.from_file(str(model_dir / 'tokenizer.json'))
    ckpt = torch.load(model_dir / 'checkpoint.pt', map_location=device, weights_only=True)

    cfg = ModelConfig(**ckpt['config'])
    model = TinyTransformer(cfg).to(device)
    model.load_state_dict(ckpt['model'])

    formatted = args.prompt if args.raw else f'<|user|> {args.prompt.strip()} <|bot|>'
    prompt_ids = tokenizer.encode(formatted).ids
    idx = torch.tensor([prompt_ids], dtype=torch.long, device=device)

    stop_ids = {
        tokenizer.token_to_id('<|endoftext|>'),
        tokenizer.token_to_id('<|user|>'),
        tokenizer.token_to_id('<|pad|>'),
    }
    stop_ids.discard(None)

    out_ids = model.generate(
        idx,
        max_new_tokens=args.max_tokens,
        temperature=args.temperature,
        top_k=args.top_k,
        stop_ids=stop_ids,
    )
    new_tokens = out_ids[0, len(prompt_ids):].tolist()
    print(tokenizer.decode(new_tokens).strip())

def main():
    parser = argparse.ArgumentParser(description='TinyTransformer CLI (GPU Pre-train + CPU Fine-tune/Run)')
    sub = parser.add_subparsers(dest='command', required=True)

    # 1. Pre-train (RTX 3050)
    p_train = sub.add_parser('train')
    p_train.add_argument('--data', required=True, help='Path to clean pre-training .txt file')
    p_train.add_argument('--out-dir', default='./bot_model')
    p_train.add_argument('--vocab-size', type=int, default=8192)
    p_train.add_argument('--seq-len', type=int, default=512)
    p_train.add_argument('--batch-size', type=int, default=8)
    p_train.add_argument("--grad-accum", type=int, default=8)
    p_train.add_argument('--steps', type=int, default=15000)
    p_train.add_argument('--lr', type=float, default=6e-4)
    p_train.add_argument('--log-every', type=int, default=100)
    p_train.add_argument('--save-every', type=int, default=1000)
    p_train.add_argument('--device', default='auto', choices=['auto', 'cuda', 'cpu'])
    p_train.add_argument('--threads', type=int, default=0)

    # 2. Periodic Fine-tune (EPYC 7002 CPU)
    p_ft = sub.add_parser('finetune')
    p_ft.add_argument('--model-dir', default='./bot_model')
    p_ft.add_argument('--data', required=True, help='Path to recent Discord chat .txt file')
    p_ft.add_argument('--replay-data', default=None, help='Path to small slice of base English .txt')
    p_ft.add_argument('--replay-ratio', type=float, default=0.25)
    p_ft.add_argument('--freeze-layers', type=int, default=6, help='Freeze bottom N of 6 blocks')
    p_ft.add_argument('--batch-size', type=int, default=8)
    p_ft.add_argument('--steps', type=int, default=40)
    p_ft.add_argument('--lr', type=float, default=1e-4)
    p_ft.add_argument('--device', default='cpu', choices=['auto', 'cuda', 'cpu'])
    p_ft.add_argument('--threads', type=int, default=16)

    # 3. Inference (EPYC 7002 CPU)
    p_run = sub.add_parser('run')
    p_run.add_argument('--model-dir', default='./bot_model')
    p_run.add_argument('--prompt', required=True)
    p_run.add_argument('--max-tokens', type=int, default=64)
    p_run.add_argument('--temperature', type=float, default=0.8)
    p_run.add_argument('--top-k', type=int, default=40)
    p_run.add_argument('--raw', action='store_true', help='Do not wrap prompt in <|user|>/<|bot|> tags')
    p_run.add_argument('--device', default='cpu', choices=['auto', 'cuda', 'cpu'])
    p_run.add_argument('--threads', type=int, default=8)

    args = parser.parse_args()
    if args.command == 'train':
        cmd_train(args)
    elif args.command == 'finetune':
        cmd_finetune(args)
    elif args.command == 'run':
        cmd_run(args)


if __name__ == '__main__':
    main()
