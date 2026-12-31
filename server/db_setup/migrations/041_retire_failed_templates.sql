-- Retire the bot templates that did not work (owner decision, Oct 30). Kept: the stale-ask templates, the 10 s
-- spot-move bids and the coin-flip control. The inactive bots were deleted on the box the same day, with their orders,
-- decisions and runs (backup: ~/backups/bots_templates_before_delete_20261030.dump on the box), except the two bots
-- that ran live and their paper twins (56b89c7f + 50e4b835 stale-ask, 094e1554 + 7ce04531 protected maker).
-- The older migrations insert these templates again on each post-merge run; this file runs after them and deletes
-- them again. The names are listed one by one, so a template that a later migration adds is never deleted here.
-- A template that still has a bot is kept (NOT EXISTS below), so btc_lab_protmaker_5m comes back for the maker probe.

DELETE FROM strategy s
WHERE s.user_id IS NULL
  AND s.strat_name IN (
      'btc_lab_afterbell_15m', 'btc_lab_afterbell_5m', 'btc_lab_calmbid_5m', 'btc_lab_deepmaker_15m',
      'btc_lab_fade_5m', 'btc_lab_fairvalue_5m', 'btc_lab_fav8090_5m', 'btc_lab_fav90_15m', 'btc_lab_favbid_5m',
      'btc_lab_hourend_1h', 'btc_lab_hourfav_1h', 'btc_lab_hourmaker_1h', 'btc_lab_hourpair_1h',
      'btc_lab_lastprint_15m', 'btc_lab_lastprint_5m', 'btc_lab_lastsec_15m', 'btc_lab_lastsec_5m',
      'btc_lab_microbid_15m', 'btc_lab_microbid_5m', 'btc_lab_momentum_5m', 'btc_lab_nestbid_15m',
      'btc_lab_nested_15m', 'btc_lab_openfair_5m', 'btc_lab_pairladder_5m', 'btc_lab_prewindow_15m',
      'btc_lab_prewindow_1h', 'btc_lab_protmaker_5m', 'btc_lab_reverse_5m', 'btc_lab_reversebid_5m',
      'btc_lab_spotbid_5m', 'btc_lab_streak_5m', 'btc_lab_trailbid_15m', 'btc_lab_trailing_15m',
      'btc_lab_trailing_5m', 'btc_late_favourite_maker_15m', 'btc_late_favourite_maker_5m',
      'btc_updown_maker_15m', 'btc_updown_maker_5m',
      'btcusdt_crypto_model_15m', 'btcusdt_crypto_model_1h', 'btcusdt_crypto_model_5m',
      'btcusdt_crypto_updown_15m', 'btcusdt_crypto_updown_5m',
      'btcusdt_crypto_updown_v2_15m', 'btcusdt_crypto_updown_v2_5m',
      'eth_lab_afterbell_5m', 'eth_lab_btclead_5m', 'eth_lab_lastsec_5m', 'eth_late_favourite_maker_5m',
      'ethusdt_crypto_model_15m', 'ethusdt_crypto_model_5m', 'ethusdt_crypto_updown_15m',
      'ethusdt_crypto_updown_v2_15m',
      'sol_lab_btclead_5m', 'sol_lab_fav90_15m', 'solusdt_crypto_updown_15m', 'solusdt_crypto_updown_v2_15m',
      'xrp_lab_fav90_15m',
      -- Not on the box on Oct 30 (deleted earlier); listed so the older migrations do not add them again.
      'btc_lab_deepscratch_15m', 'btc_lab_deepsig_15m', 'btc_lab_microfav_15m', 'btc_lab_microfav_5m',
      'btc_lab_spot10fav_5m', 'btc_lab_spot10floor_5m', 'btc_lab_spot10scratch_5m', 'btc_lab_spot10sig_5m',
      'btc_lab_spotbidscratch_5m', 'btc_lab_staleaskm0_5m', 'btc_lab_staleaskm1_5m', 'btc_lab_staleaskm2_5m',
      'btc_lab_staleaskp2_5m', 'btc_lab_trailbid30_15m'
  )
  AND NOT EXISTS (SELECT 1 FROM strategy_instance si WHERE si.strat_name = s.strat_name);
