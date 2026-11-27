//! Shared Hikari geometry, input cost and lock rules for the development TBP arena.
use hikari_rei::{
    board::{Board, PieceKind},
    movegen::path::find_arena_path,
    protocol::from_tbp,
};
use serde_json::{Value, json};
use std::io::{self, BufRead};
fn handle(v: Value) -> Result<Value, String> {
    let mut b: Board = serde_json::from_value(v["board"].clone()).map_err(|e| e.to_string())?;
    let q: Vec<PieceKind> =
        serde_json::from_value(v["queue"].clone()).map_err(|e| e.to_string())?;
    if v["op"] == "legal" {
        return Ok(
            json!({"legal": ([q[0], b.hold.unwrap_or(q[1])].into_iter().any(|k| !hikari_rei::movegen::generate(&b,k).is_empty()))}),
        );
    }
    let requested = from_tbp(&v["move"])?;
    let hold = requested.kind != q[0];
    let consumed = if hold && b.hold.is_none() { 2 } else { 1 };
    if hold && Some(requested.kind) != b.hold.or_else(|| q.get(1).copied()) {
        return Err("piece is neither active nor hold".into());
    }
    let path = find_arena_path(&b, requested, hold)
        .ok_or("unreachable physical placement under shared SRS/input rules")?;
    let p = path.result.ok_or("placement path has no piece")?;
    if b.collides(p) || !b.collides(p.shifted(0, -1)) {
        return Err("placement is not grounded".into());
    }
    if hold {
        b.hold = Some(q[0]);
    }
    for &kind in &q[..consumed] {
        if !b.take_from_bag(kind) {
            return Err("inconsistent seven bag".into());
        }
    }
    let lock = b.lock(p);
    Ok(
        json!({"board":b,"consumed":consumed,"frames":path.time.max(1),"path":path,"attack":lock.attack().max(0),"lines":lock.lines(),"death":lock.death}),
    )
}
fn main() {
    for line in io::stdin().lock().lines() {
        let result = line
            .map_err(|e| e.to_string())
            .and_then(|s| serde_json::from_str(&s).map_err(|e| e.to_string()))
            .and_then(handle);
        println!(
            "{}",
            match result {
                Ok(v) => v,
                Err(e) => json!({"error":e}),
            }
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn equivalent_s_rotation_and_empty_hold_preserve_cells_and_draws() {
        let out = handle(json!({"board":Board::default(),"queue":["I","S","T"],
            "move":{"location":{"type":"S","orientation":"east","x":0,"y":1},"spin":"none"}}))
        .unwrap();
        assert_eq!(out["consumed"], 2);
        assert_eq!(out["board"]["hold"], "I");
        assert_eq!(out["board"]["rows"][0], 2);
        assert_eq!(out["board"]["rows"][1], 3);
        assert_eq!(out["board"]["rows"][2], 1);
        assert_eq!(out["board"]["bag"], 94);
    }
    #[test]
    fn shared_perfect_clear_attack_is_ten() {
        let mut board = Board::default();
        board.rows[0] = 1008;
        let out = handle(json!({"board":board,"queue":["I","S","T"],
            "move":{"location":{"type":"I","orientation":"north","x":1,"y":0},"spin":"none"}}))
        .unwrap();
        assert_eq!(out["attack"], 10);
        assert_eq!(out["lines"], 1);
        assert!(
            out["board"]["rows"]
                .as_array()
                .unwrap()
                .iter()
                .all(|x| x == 0)
        );
    }
    #[test]
    fn wrong_piece_is_rejected() {
        assert!(
            handle(json!({"board":Board::default(),"queue":["I","S","T"],
            "move":{"location":{"type":"O","orientation":"north","x":0,"y":0},"spin":"none"}}))
            .is_err()
        );
    }

    #[test]
    fn external_tucks_beyond_mirai_cost_limit_can_be_planned() {
        use hikari_rei::movegen::{Instruction, Path, generate};

        for (rows, queue, hold, kind, x, y) in [
            (
                &[767, 767, 1021, 1016, 12, 24][..],
                ["L", "J", "Z", "S", "T", "I"],
                PieceKind::T,
                "L",
                5,
                4,
            ),
            (
                &[974, 920],
                ["L", "I", "J", "O", "S", "Z"],
                PieceKind::S,
                "S",
                5,
                0,
            ),
            (
                &[1022, 991, 527, 776],
                ["Z", "O", "J", "I", "S", "J"],
                PieceKind::T,
                "Z",
                7,
                2,
            ),
        ] {
            let mut b = Board {
                hold: Some(hold),
                ..Board::default()
            };
            b.rows[..rows.len()].copy_from_slice(rows);
            let mv =
                json!({"location":{"type":kind,"orientation":"north","x":x,"y":y},"spin":"none"});
            let piece = from_tbp(&mv).unwrap();
            assert!(
                !generate(&b, piece.kind)
                    .iter()
                    .any(|p| p.piece.cells() == piece.cells())
            );
            let result = handle(json!({"board":b,"queue":queue,"move":mv})).unwrap();
            let path: Path = serde_json::from_value(result["path"].clone()).unwrap();
            assert_eq!(path.hold, kind != queue[0]);
            assert!(path.time >= 20);
            let mut current = b.spawn(piece.kind).unwrap();
            let mut previous = Instruction::None;
            let mut time = 0;
            for instruction in path.instructions {
                let from = current;
                current = match instruction {
                    Instruction::Left => current.shifted(-1, 0),
                    Instruction::Right => current.shifted(1, 0),
                    Instruction::Cw => b.rotate(current, true).unwrap(),
                    Instruction::Ccw => b.rotate(current, false).unwrap(),
                    Instruction::SonicDrop => b.sonic_drop(current).unwrap(),
                    Instruction::None => unreachable!(),
                };
                assert!(!b.collides(current));
                time += if instruction == Instruction::SonicDrop {
                    2 * i32::from(from.y - current.y)
                } else {
                    1
                };
                time += i32::from(previous == instruction);
                previous = instruction;
            }
            assert_eq!(time, path.time);
            assert_eq!(b.sonic_drop(current).unwrap().cells(), piece.cells());
        }
    }
}
