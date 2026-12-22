from datetime import date, timedelta
from decimal import Decimal
from src.extraction import TransactionDirection
from src.reconciliation.extension.anomaly import detect_anomalies
from tests.factories import AtomicTransactionFactory

OUT = TransactionDirection.OUT


async def test_detect_new_merchant_anomaly(db, test_user):
    txn = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        amount=Decimal("30.00"),
        direction=OUT,
        txn_date=date.today(),
        description="BRANDNEWSHOP online",
    )
    await db.commit()
    anomalies = await detect_anomalies(db, txn, user_id=test_user.id)
    types = [a.anomaly_type for a in anomalies]
    assert "NEW_MERCHANT" in types


async def test_detect_frequency_spike(db, test_user):
    today = date.today()
    for i in range(6):
        await AtomicTransactionFactory.create_async(
            db,
            user_id=test_user.id,
            amount=Decimal("10.00"),
            direction=OUT,
            txn_date=today,
            description=f"COFFEESHOP order-{i}",
        )
    target_txn = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        amount=Decimal("10.00"),
        direction=OUT,
        txn_date=today,
        description="COFFEESHOP order-7",
    )
    await db.commit()
    anomalies = await detect_anomalies(db, target_txn, user_id=test_user.id)
    types = [a.anomaly_type for a in anomalies]
    assert "FREQUENCY_SPIKE" in types
