const WALLET_RE = /0x[a-fA-F0-9]{40}/;

export function parseWalletAddress(raw: string): string {
  const match = (raw || "").trim().match(WALLET_RE);
  return match ? match[0].toLowerCase() : "";
}

export function isWalletQuery(raw: string): boolean {
  return (raw || "").trim().toLowerCase().startsWith("0x");
}

export function shortenWallet(address: string): string {
  const wallet = parseWalletAddress(address) || address;
  if (wallet.length < 12) return wallet;
  return `${wallet.slice(0, 6)}…${wallet.slice(-4)}`;
}
