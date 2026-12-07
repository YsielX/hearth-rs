use std::path::PathBuf;

use hearth_core::{Game, PlayerCommand, PlayerId, Replay, Zone};
use hearth_script::LuaCardRuntime;

#[test]
fn stolen_minion_bounced_to_full_owner_hand_has_consistent_graveyard_controller() {
    let replay: Replay =
        serde_json::from_str(include_str!("fixtures/stolen_minion_bounce_full_hand.json")).unwrap();
    let runtime =
        LuaCardRuntime::load_dir(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data"))
            .unwrap();
    let mut game = Game::from_replay(runtime, &replay).unwrap();
    let target = game
        .state()
        .player(PlayerId::TWO)
        .board
        .iter()
        .copied()
        .find(|id| {
            let entity = game.state().entity(*id).unwrap();
            entity.owner == PlayerId::ONE && entity.card_id == "ICC_214"
        })
        .unwrap();
    assert_eq!(game.state().player(PlayerId::ONE).hand.len(), 10);
    let dream = game
        .state()
        .player(PlayerId::TWO)
        .hand
        .iter()
        .copied()
        .find(|id| game.state().entity(*id).unwrap().card_id == "DREAM_04")
        .unwrap();

    game.dispatch(PlayerCommand::PlayCard {
        card: dream,
        target: Some(target),
    })
    .unwrap();

    let minion = game.state().entity(target).unwrap();
    assert_eq!(minion.zone, Zone::Graveyard);
    assert_eq!(minion.owner, PlayerId::ONE);
    assert_eq!(minion.controller, PlayerId::ONE);
    assert!(
        game.state()
            .player(PlayerId::ONE)
            .graveyard
            .contains(&target)
    );
    assert!(!game.state().player(PlayerId::TWO).board.contains(&target));
    assert!(
        !game
            .state()
            .player(PlayerId::TWO)
            .graveyard
            .contains(&target)
    );
    Game::from_replay(
        LuaCardRuntime::load_dir(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data"))
            .unwrap(),
        &game.replay(),
    )
    .unwrap();
}
