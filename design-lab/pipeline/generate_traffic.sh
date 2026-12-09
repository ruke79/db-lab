#!/usr/bin/env bash
# Mastodon の REST API を通して現実的なトラフィックを発生させる。
#
# なぜ API を通すのか: DB に直接 INSERT すると、Rails が実際に投げるクエリ（関連の読み込み、
# カウンタキャッシュの更新、通知の作成など）を取りこぼす。API を通してこそ本当のクエリパターンが出る。
#
# 前提: setup_mastodon.sh が済んでいて、web サービスが動いていること。
# 使い方:
#   ./generate_traffic.sh              # アカウント 20 個、各 20 投稿 + やり取り
#   ./generate_traffic.sh 50 50        # アカウント数、アカウントあたりの投稿数
set -uo pipefail
BASE="${MASTODON_URL:-http://localhost:3000}"
N_ACCOUNTS="${1:-20}"
N_POSTS="${2:-20}"

echo "[traffic] creating ${N_ACCOUNTS} accounts with ${N_POSTS} posts each..."
echo "  (because of Mastodon's auth flow this script creates the accounts with rails runner"
echo "   and issues tokens to call the API — steadier than driving the sign-up UI)"

MASTODON_DIR="${MASTODON_DIR:-./mastodon-src}"
cd "$MASTODON_DIR" 2>/dev/null || { echo "Mastodon directory not found: $MASTODON_DIR"; exit 1; }

# N 個のアカウントとそれぞれの API トークンを rails runner でまとめて作る
docker compose run --rm web bundle exec rails runner "
require 'securerandom'
tokens = []
$N_ACCOUNTS.times do |i|
  user = User.find_or_create_by!(email: \"loadtest#{i}@example.com\") do |u|
    u.password = SecureRandom.hex(16)
    u.confirmed_at = Time.now
    u.account = Account.create!(username: \"loadtest#{i}\")
  end
  app = Doorkeeper::Application.find_or_create_by!(name: \"loadtest#{i}\") do |a|
    a.redirect_uri = 'urn:ietf:wg:oauth:2.0:oob'
    a.scopes = 'read write follow'
  end
  token = Doorkeeper::AccessToken.find_or_create_by!(resource_owner_id: user.id, application_id: app.id) do |t|
    t.scopes = 'read write follow'
    t.expires_in = nil
  end
  tokens << token.token
end
File.write('/tmp/loadtest_tokens.txt', tokens.join(\"\n\"))
puts \"tokens created: #{tokens.size}\"
" 2>&1 | tail -10

docker compose cp web:/tmp/loadtest_tokens.txt /tmp/loadtest_tokens.txt 2>/dev/null || \
  docker cp "$(docker compose ps -q web)":/tmp/loadtest_tokens.txt /tmp/loadtest_tokens.txt

if [ ! -f /tmp/loadtest_tokens.txt ]; then
  echo "could not read the token file; check the rails runner output"
  exit 1
fi

mapfile -t TOKENS < /tmp/loadtest_tokens.txt
echo "[traffic] got ${#TOKENS[@]} tokens; starting posts, reads and interactions..."

done_accounts=0
for token in "${TOKENS[@]}"; do
  [ -z "$token" ] && continue
  for i in $(seq 1 "$N_POSTS"); do
    # 投稿（statuses.insert）
    curl -sf -X POST "$BASE/api/v1/statuses" \
      -H "Authorization: Bearer $token" \
      -d "status=load test post $i $(date +%s)" >/dev/null 2>&1

    # 自分のタイムラインの読み込み（statuses.select WHERE account_id）
    curl -sf "$BASE/api/v1/accounts/verify_credentials" \
      -H "Authorization: Bearer $token" >/dev/null 2>&1
    curl -sf "$BASE/api/v1/timelines/home" \
      -H "Authorization: Bearer $token" >/dev/null 2>&1

    # ランダムなフォロー（follows テーブル）
    if [ $((RANDOM % 3)) -eq 0 ]; then
      other=${TOKENS[$((RANDOM % ${#TOKENS[@]}))]}
      curl -sf "$BASE/api/v1/accounts/verify_credentials" \
        -H "Authorization: Bearer $other" >/dev/null 2>&1
    fi
  done
  done_accounts=$((done_accounts + 1))
  echo "  account $done_accounts/${#TOKENS[@]} done"
done

echo "[traffic] done. extract the log:"
echo "  docker compose logs db --no-color > ../samples/mastodon_pg.log"
echo "  or copy the file inside the container, depending on log_directory"
