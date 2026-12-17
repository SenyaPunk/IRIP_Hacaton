package ru.dinastiya.pulsefood;

import org.junit.Test;
import static org.junit.Assert.*;

public class OrderSnapshotTest {
    @Test public void onlyPendingOrdersKeepTheConnectionOpen() {
        for (String status : new String[]{"awaiting_payment", "paid", "cooking", "awaiting_decision"}) {
            OrderSnapshot result = new OrderSnapshot();
            result.add(12, 1, status);
            assertTrue(result.waiting);
            assertTrue(result.ready.isEmpty());
        }
        OrderSnapshot result = new OrderSnapshot();
        for (String status : new String[]{"issued", "not_picked_up", "cancelled", "expired"}) {
            result.add(12, 1, status);
        }
        assertFalse(result.waiting);
        assertTrue(result.ready.isEmpty());
    }

    @Test public void readyUsesThePermanentIdEvenWhenTheDisplayNumberRepeats() {
        OrderSnapshot result = new OrderSnapshot();
        result.add(10, 4, "ready");
        result.add(10, 4, "ready");
        result.add(11, 4, "ready");
        assertEquals(2, result.ready.size());
        assertEquals(Integer.valueOf(4), result.ready.get("11"));
        assertFalse(result.waiting);
        result.add(12, 5, "paid");
        assertTrue(result.waiting);
    }

    @Test public void reactsOnlyToOrderAndResyncEvents() {
        assertTrue(OrderSnapshot.shouldRefresh("event: resync"));
        assertTrue(OrderSnapshot.shouldRefresh("event:order"));
        assertFalse(OrderSnapshot.shouldRefresh("event: push"));
        assertFalse(OrderSnapshot.shouldRefresh("data: order"));
        assertFalse(OrderSnapshot.shouldRefresh(": ping"));
    }
}
