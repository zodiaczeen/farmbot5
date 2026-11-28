package com.personal.farmbot5;

import android.os.Build;
import android.service.quicksettings.Tile;
import android.service.quicksettings.TileService;

public class FarmBotTileService extends TileService {
    @Override
    public void onStartListening() {
        super.onStartListening();
        new Thread(() -> {
            FarmBotApi.StatusSnapshot snap = FarmBotApi.fetchStatus(this);
            applyTile(snap);
        }).start();
    }

    @Override
    public void onClick() {
        super.onClick();
        Tile tile = getQsTile();
        if (tile != null) {
            if (Build.VERSION.SDK_INT >= 29) {
                tile.setSubtitle("Updating...");
            }
            tile.updateTile();
        }
        new Thread(() -> {
            FarmBotApi.StatusSnapshot before = FarmBotApi.fetchStatus(this);
            if (before.online) {
                if (before.anyRunning && !before.allPaused) {
                    FarmBotApi.sendActionAll(this, "pause");
                } else if (before.anyRunning) {
                    FarmBotApi.sendActionAll(this, "resume");
                } else {
                    FarmBotApi.sendActionAll(this, "start");
                }
            }
            FarmBotApi.StatusSnapshot after = FarmBotApi.fetchStatus(this);
            applyTile(after);
            FarmBotWidget.updateAll(this);
        }).start();
    }

    private void applyTile(FarmBotApi.StatusSnapshot snap) {
        Tile tile = getQsTile();
        if (tile == null) return;
        tile.setLabel("FarmBot 5");
        if (!snap.online) {
            tile.setState(Tile.STATE_UNAVAILABLE);
        } else if (snap.anyRunning && !snap.allPaused) {
            tile.setState(Tile.STATE_ACTIVE);
        } else {
            tile.setState(Tile.STATE_INACTIVE);
        }
        if (Build.VERSION.SDK_INT >= 29) {
            tile.setSubtitle(snap.badge);
        }
        tile.updateTile();
    }
}
