from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .finance import batch_financials
from .models import (
    Batch,
    Expense,
    ExpenseCategory,
    ExpenseFunding,
    FeedConsumption,
    FeedFormula,
    FeedFormulaItem,
    FeedInventory,
    FeedPreparation,
    FeedPreparationItem,
    FeedType,
    Mortality,
    ProphylaxisProgram,
    Sale,
    TreatmentLog,
)


class BatchWorkflowTests(TestCase):
    def setUp(self):
        self.start_date = timezone.localdate() - timedelta(days=9)
        self.batch = Batch.objects.create(
            name="Lot test",
            start_date=self.start_date,
            initial_quantity=100,
            unit_cost_chick=Decimal("2.50"),
        )

    def test_age_stock_and_mortality_rate(self):
        Mortality.objects.create(batch=self.batch, date=self.start_date, count=2)
        Sale.objects.create(
            batch=self.batch,
            date=timezone.localdate(),
            quantity_sold=10,
            unit_price=Decimal("12.00"),
        )
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_age_days, 10)
        self.assertEqual(self.batch.current_stock, 88)
        self.assertEqual(self.batch.mortality_rate, Decimal("2.00"))
        self.assertEqual(self.batch.sales.get().total_amount, Decimal("120.00"))

    def test_batch_creation_generates_treatments_from_program(self):
        program = ProphylaxisProgram.objects.create(
            name="Vaccin test",
            target_day=10,
            medicine_name="Vaccin",
            administration_route="Eau",
        )
        treatment = TreatmentLog.objects.get(batch=self.batch, program=program, target_day=10)
        self.assertEqual(treatment.date_planned, self.start_date + timedelta(days=9))

    def test_completed_treatment_date_is_not_rewritten(self):
        program = ProphylaxisProgram.objects.create(
            name="Soin terminé",
            target_day=3,
            medicine_name="Produit",
        )
        treatment = TreatmentLog.objects.get(batch=self.batch, program=program, target_day=3)
        treatment.is_completed = True
        treatment.date_administered = timezone.localdate()
        treatment.save()
        new_start = self.start_date + timedelta(days=2)
        self.batch.start_date = new_start
        self.batch.save(update_fields=["start_date"])
        treatment.refresh_from_db()
        self.assertEqual(treatment.date_planned, self.start_date + timedelta(days=2))
        self.assertTrue(treatment.is_completed)

    def test_stock_summary_converts_sacks_and_kilograms(self):
        FeedInventory.objects.create(
            feed_type=FeedType.STARTER,
            purchase_date=self.start_date,
            bags_purchased=2,
            bag_weight_kg=Decimal("25.00"),
            unit_price=Decimal("20.00"),
        )
        FeedConsumption.objects.create(
            batch=self.batch,
            date=timezone.localdate(),
            feed_type=FeedType.STARTER,
            bags_consumed=Decimal("0.500"),
        )
        FeedConsumption.objects.create(
            batch=self.batch,
            date=timezone.localdate(),
            feed_type=FeedType.STARTER,
            kg_consumed=Decimal("5.00"),
        )
        stock = FeedInventory.stock_summary()[FeedType.STARTER]
        self.assertEqual(stock["remaining_kg"], Decimal("32.50"))
        self.assertEqual(stock["remaining_bags"], Decimal("1.30"))

    def test_financials_include_chick_cost_and_sales(self):
        Sale.objects.create(
            batch=self.batch,
            date=timezone.localdate(),
            quantity_sold=10,
            unit_price=Decimal("12.00"),
        )
        financials = batch_financials(self.batch)
        self.assertEqual(financials["revenue"], Decimal("120.00"))
        self.assertEqual(financials["direct_costs"], Decimal("250.00"))
        self.assertEqual(financials["net"], Decimal("-130.00"))

    def test_setup_command_seeds_known_batch_without_fake_expenses(self):
        Batch.objects.all().delete()
        call_command(
            "setup_farm",
            initial_quantity=250,
            unit_cost=Decimal("1.25"),
            stdout=StringIO(),
        )
        batch = Batch.objects.get(name="Lot #1 - Octobre 2026")
        self.assertEqual(batch.start_date.isoformat(), "2026-10-07")
        self.assertEqual(batch.initial_quantity, 250)
        self.assertEqual(batch.mortalities.get().count, 1)
        self.assertEqual(batch.expenses.count(), 0)

    def test_dashboard_renders_for_authenticated_user(self):
        user = get_user_model().objects.create_user(username="farm-user", password="test-password")
        self.client.force_login(user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lot test")
        self.assertContains(response, "mortality-labels")
        history_response = self.client.get("/lots/")
        self.assertEqual(history_response.status_code, 200)
        self.assertContains(history_response, "Voir le bilan")

    def test_views_expenses_sales_stocks_and_treatments(self):
        user = get_user_model().objects.create_user(username="testadmin", password="password123")
        self.client.force_login(user)

        # Treatments view
        resp = self.client.get("/soins/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Calendrier de prophylaxie")

        # Expenses view
        resp = self.client.get("/depenses/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Livre des dépenses")

        # Sales view
        resp = self.client.get("/ventes/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Historique des ventes")

        # Stocks view
        resp = self.client.get("/stocks/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Disponibilités en stock")

    def test_close_batch_sets_end_date(self):
        user = get_user_model().objects.create_user(username="closer", password="password123", is_staff=True)
        self.client.force_login(user)
        resp = self.client.post(f"/lots/{self.batch.pk}/cloturer/")
        self.assertEqual(resp.status_code, 302)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, Batch.Status.CLOSED)
        self.assertIsNotNone(self.batch.end_date)

    def test_setup_farm_with_initial_expenses(self):
        Batch.objects.all().delete()
        call_command(
            "setup_farm",
            initial_quantity=500,
            unit_cost=Decimal("500.00"),
            with_initial_expenses=True,
            stdout=StringIO(),
        )
        batch = Batch.objects.get(name="Lot #1 - Octobre 2026")
        self.assertEqual(batch.initial_quantity, 500)
        self.assertGreater(batch.expenses.count(), 0)
        self.assertTrue(FeedInventory.objects.exists())

    def test_daily_entry_create_modify_and_delete(self):
        user = get_user_model().objects.create_user(username="journaluser", password="password123", is_staff=True)
        self.client.force_login(user)

        entry_date = self.start_date + timedelta(days=1)
        # 1. Create entry
        resp = self.client.post("/journal/", {
            "date": entry_date.isoformat(),
            "mortality_count": 2,
            "cause_suspected": Mortality.Cause.DISEASE,
            "mortality_notes": "Signes de faiblesse",
            "feed_type": FeedType.STARTER,
            "bags_consumed": "0.500",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(Mortality.objects.filter(batch=self.batch, date=entry_date).count(), 1)
        self.assertEqual(Mortality.objects.get(batch=self.batch, date=entry_date).count, 2)
        self.assertEqual(FeedConsumption.objects.get(batch=self.batch, date=entry_date).bags_consumed, Decimal("0.500"))

        # 2. Inspect edit page
        resp_get = self.client.get(f"/journal/?date={entry_date.isoformat()}")
        self.assertEqual(resp_get.status_code, 200)
        self.assertTrue(resp_get.context["is_editing"])

        # 3. Modify entry (update mortality to 5 and change bags to 1.0)
        resp_update = self.client.post("/journal/", {
            "date": entry_date.isoformat(),
            "mortality_count": 5,
            "cause_suspected": Mortality.Cause.DISEASE,
            "mortality_notes": "Mise à jour constatée",
            "feed_type": FeedType.STARTER,
            "bags_consumed": "1.000",
        })
        self.assertEqual(resp_update.status_code, 302)
        # Verify no duplicate entries created
        self.assertEqual(Mortality.objects.filter(batch=self.batch, date=entry_date).count(), 1)
        self.assertEqual(Mortality.objects.get(batch=self.batch, date=entry_date).count, 5)
        self.assertEqual(FeedConsumption.objects.get(batch=self.batch, date=entry_date).bags_consumed, Decimal("1.000"))

        # 4. Delete entry
        resp_del = self.client.post(f"/journal/supprimer/{entry_date.isoformat()}/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(Mortality.objects.filter(batch=self.batch, date=entry_date).exists())
        self.assertFalse(FeedConsumption.objects.filter(batch=self.batch, date=entry_date).exists())

    def test_daily_entry_multi_feed_transition_and_stock_shortage_notification(self):
        user = get_user_model().objects.create_user(username="transition_user", password="password123", is_staff=True)
        self.client.force_login(user)

        # 1. Provide small starter stock (10 kg) and grower stock (20 kg)
        FeedInventory.objects.create(
            batch=self.batch,
            feed_type=FeedType.STARTER,
            purchase_date=self.start_date,
            purchase_mode=FeedInventory.PurchaseMode.RETAIL,
            quantity_kg=Decimal("10.00"),
            unit_price=Decimal("400.00"),
        )
        FeedInventory.objects.create(
            batch=self.batch,
            feed_type=FeedType.GROWER,
            purchase_date=self.start_date,
            purchase_mode=FeedInventory.PurchaseMode.RETAIL,
            quantity_kg=Decimal("20.00"),
            unit_price=Decimal("400.00"),
        )

        entry_date = self.start_date + timedelta(days=5)

        # 2. Record daily entry with multiple feeds on same day:
        # Starter: 15 kg (which is > 10 kg available stock -> triggers stock shortage notification!)
        # Grower: 12 kg (which is <= 20 kg available stock)
        resp = self.client.post("/journal/", {
            "date": entry_date.isoformat(),
            "mortality_count": 0,
            "starter_kg": "15.00",
            "grower_kg": "12.00",
        }, follow=True)

        self.assertEqual(resp.status_code, 200)

        # Verify warning message notification in response
        messages_list = list(resp.context["messages"])
        warning_messages = [m.message for m in messages_list if "Alerte stock" in m.message or "Stock insuffisant" in m.message]
        self.assertTrue(len(warning_messages) >= 1)
        self.assertIn("Démarrage", warning_messages[0])

        # Verify database has TWO feed consumptions on this EXACT date for this batch
        consumptions = FeedConsumption.objects.filter(batch=self.batch, date=entry_date).order_by("feed_type")
        self.assertEqual(consumptions.count(), 2)

        starter_c = consumptions.get(feed_type=FeedType.STARTER)
        grower_c = consumptions.get(feed_type=FeedType.GROWER)
        self.assertEqual(starter_c.kg_consumed, Decimal("15.00"))
        self.assertEqual(grower_c.kg_consumed, Decimal("12.00"))

        # 3. Check edit view loads both feeds
        resp_edit = self.client.get(f"/journal/?date={entry_date.isoformat()}")
        self.assertEqual(resp_edit.status_code, 200)
        self.assertEqual(resp_edit.context["form"]["starter_kg"].value(), Decimal("15.00"))
        self.assertEqual(resp_edit.context["form"]["grower_kg"].value(), Decimal("12.00"))

    def test_expense_creation_medication_date_handling(self):
        user = get_user_model().objects.create_user(username="vetuser", password="password123", is_staff=True)
        self.client.force_login(user)

        from .models import ExpenseCategory
        cat_vet, _ = ExpenseCategory.objects.get_or_create(name="Vétérinaire / Médicaments")

        today_str = timezone.localdate().isoformat()
        resp = self.client.post("/depenses/nouvelle/", {
            "batch": self.batch.pk,
            "category": cat_vet.pk,
            "date": today_str,
            "designation": "Vaccin Gumboro",
            "amount": "4500",
        }, follow=True)

        self.assertEqual(resp.status_code, 200)
        expense = Expense.objects.filter(designation="Vaccin Gumboro").first()
        self.assertIsNotNone(expense)
        self.assertEqual(expense.amount, Decimal("4500.00"))
        self.assertEqual(expense.category, cat_vet)

    def test_prophylaxis_daily_program_range_duplicate_and_clear(self):
        user = get_user_model().objects.create_user(username="proguser", password="password123", is_staff=True)
        self.client.force_login(user)

        # 1. Access 45-day timetable view
        resp = self.client.get("/prophylaxie/programme/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Programme de Médicaments (J1 à J45)")
        self.assertEqual(len(resp.context["calendar_days"]), 45)

        # 2. Add medication for range J1 to J2: Tetracolivit
        resp_post = self.client.post("/prophylaxie/programme/nouveau/", {
            "start_day": 1,
            "end_day": 2,
            "medicine_name": "Tétracolivit",
            "administration_route": "Eau de boisson",
            "dosage": "1g / litre",
            "notes": "Matin",
        })
        self.assertEqual(resp_post.status_code, 302)
        self.assertTrue(ProphylaxisProgram.objects.filter(target_day=1, medicine_name="Tétracolivit").exists())
        self.assertTrue(ProphylaxisProgram.objects.filter(target_day=2, medicine_name="Tétracolivit").exists())

        # 3. Duplicate day 2 to day 3
        resp_dup = self.client.get("/prophylaxie/programme/jour/2/dupliquer/")
        self.assertEqual(resp_dup.status_code, 302)
        self.assertTrue(ProphylaxisProgram.objects.filter(target_day=3, medicine_name="Tétracolivit").exists())

        # 4. Clear day 1
        resp_clear = self.client.post("/prophylaxie/programme/jour/1/effacer/")
        self.assertEqual(resp_clear.status_code, 302)
        self.assertFalse(ProphylaxisProgram.objects.filter(target_day=1).exists())

    def test_batch_ordered_and_bonus_quantities_and_financials(self):
        batch = Batch.objects.create(
            name="Lot 400 Sujets + 8 Bonus",
            start_date=timezone.localdate(),
            ordered_quantity=400,
            bonus_quantity=8,
            unit_cost_chick=Decimal("750.00"),
        )
        self.assertEqual(batch.initial_quantity, 408)
        self.assertEqual(batch.chick_cost, Decimal("300000.00"))
        self.assertEqual(batch.effective_unit_cost, Decimal("735.29"))

        financials = batch_financials(batch)
        self.assertEqual(financials["direct_costs"], Decimal("300000.00"))

    def test_batch_create_and_edit_views(self):
        user = get_user_model().objects.create_user(username="batchmgr", password="password123", is_staff=True)
        self.client.force_login(user)

        # 1. Create a new batch
        resp_create = self.client.post("/lots/nouveau/", {
            "name": "Lot Test Création",
            "start_date": timezone.localdate().isoformat(),
            "target_duration_days": 45,
            "ordered_quantity": 400,
            "bonus_quantity": 8,
            "unit_cost_chick": "750.00",
            "notes": "Test bonus",
        })
        self.assertEqual(resp_create.status_code, 302)
        created_batch = Batch.objects.get(name="Lot Test Création")
        self.assertEqual(created_batch.initial_quantity, 408)
        self.assertEqual(created_batch.ordered_quantity, 400)
        self.assertEqual(created_batch.bonus_quantity, 8)
        self.assertEqual(created_batch.chick_cost, Decimal("300000.00"))

        # 2. Edit the batch
        resp_edit = self.client.post(f"/lots/{created_batch.pk}/modifier/", {
            "name": "Lot Test Modifié",
            "start_date": timezone.localdate().isoformat(),
            "target_duration_days": 42,
            "ordered_quantity": 500,
            "bonus_quantity": 10,
            "unit_cost_chick": "700.00",
            "notes": "Modifié",
        })
        self.assertEqual(resp_edit.status_code, 302)
        created_batch.refresh_from_db()
        self.assertEqual(created_batch.name, "Lot Test Modifié")
        self.assertEqual(created_batch.ordered_quantity, 500)
        self.assertEqual(created_batch.bonus_quantity, 10)
        self.assertEqual(created_batch.initial_quantity, 510)
        self.assertEqual(created_batch.chick_cost, Decimal("350000.00"))

        # 3. Check Expense is created with category Poussins and correct amount
        chick_exp = Expense.objects.get(batch=created_batch, category__name="Poussins")
        self.assertEqual(chick_exp.amount, Decimal("350000.00"))

        # 4. Expense list displays this expense
        resp_expenses = self.client.get(f"/depenses/?batch={created_batch.pk}")
        self.assertEqual(resp_expenses.status_code, 200)
        self.assertContains(resp_expenses, "350\xa0000")
        self.assertContains(resp_expenses, "Poussins")

    def test_feed_purchase_creates_and_syncs_expense(self):
        user = get_user_model().objects.create_user(username="stockmgr", password="password123", is_staff=True)
        self.client.force_login(user)

        # 1. Add feed stock via form
        post_data = {
            "batch": self.batch.pk,
            "feed_type": FeedType.STARTER,
            "purchase_date": timezone.localdate().isoformat(),
            "bags_purchased": 4,
            "bag_weight_kg": "50.00",
            "unit_price": "22500.00",
            "supplier": "Provendeur Central",
            "notes": "4 sacs démarrage",
        }
        resp = self.client.post("/stocks/aliments/ajouter/", post_data)
        self.assertEqual(resp.status_code, 302)

        # 2. Verify FeedInventory was created
        inventory = FeedInventory.objects.get(supplier="Provendeur Central")
        self.assertEqual(inventory.bags_purchased, 4)
        self.assertEqual(inventory.total_cost, Decimal("90000.00"))
        self.assertIsNotNone(inventory.expense)

        # 3. Verify Expense was automatically created
        expense = inventory.expense
        self.assertEqual(expense.amount, Decimal("90000.00"))
        self.assertEqual(expense.category.name, "Aliment")
        self.assertEqual(expense.batch, self.batch)

        # 4. Verify Expense appears in Dépenses view
        resp_exp = self.client.get("/depenses/")
        self.assertEqual(resp_exp.status_code, 200)
        self.assertContains(resp_exp, "90\xa0000")
        self.assertContains(resp_exp, "Aliment")

        # 5. Verify Stocks view displays purchase with linked expense
        resp_stocks = self.client.get("/stocks/")
        self.assertEqual(resp_stocks.status_code, 200)
        self.assertContains(resp_stocks, "90\xa0000")
        self.assertContains(resp_stocks, "Liée")

        # 6. Verify Dashboard displays this expense in direct costs
        resp_dash = self.client.get("/")
        self.assertEqual(resp_dash.status_code, 200)
        self.assertContains(resp_dash, "Aliment")

        # 7. Edit the feed purchase
        edit_data = post_data.copy()
        edit_data["bags_purchased"] = 6  # 6 * 22500 = 135000
        resp_edit = self.client.post(f"/stocks/aliments/{inventory.pk}/modifier/", edit_data)
        self.assertEqual(resp_edit.status_code, 302)
        inventory.refresh_from_db()
        self.assertEqual(inventory.bags_purchased, 6)
        expense.refresh_from_db()
        self.assertEqual(expense.amount, Decimal("135000.00"))

        # 8. Delete the feed purchase
        resp_del = self.client.post(f"/stocks/aliments/{inventory.pk}/supprimer/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(FeedInventory.objects.filter(pk=inventory.pk).exists())
        self.assertFalse(Expense.objects.filter(pk=expense.pk).exists())

    def test_read_only_user_permissions(self):
        # Visitor account: is_staff=False, is_superuser=False
        readonly_user = get_user_model().objects.create_user(
            username="readonly_visitor", password="user123!", is_staff=False, is_superuser=False
        )
        self.client.force_login(readonly_user)

        # 1. Verification of read-only access on all consultation views (HTTP 200)
        consult_urls = [
            "/",
            "/lots/",
            "/journal/",
            "/soins/",
            "/depenses/",
            "/stocks/",
            "/ventes/",
            "/prophylaxie/programme/",
            f"/lots/{self.batch.pk}/bilan/",
        ]
        for url in consult_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {url}")

        # 2. Blocked from mutations (redirected with warning, zero database changes)
        # Attempt to create a batch
        resp_batch = self.client.post("/lots/nouveau/", {
            "name": "Lot Non Autorisé",
            "start_date": timezone.localdate().isoformat(),
            "target_duration_days": 45,
            "ordered_quantity": 100,
            "bonus_quantity": 0,
            "unit_cost_chick": "500.00",
        }, follow=True)
        self.assertFalse(Batch.objects.filter(name="Lot Non Autorisé").exists())
        self.assertContains(resp_batch, "Action non autorisée")

        # Attempt daily entry
        resp_daily = self.client.post("/journal/", {
            "date": timezone.localdate().isoformat(),
            "mortality_count": 10,
            "cause_suspected": Mortality.Cause.DISEASE,
        }, follow=True)
        self.assertFalse(Mortality.objects.filter(count=10).exists())
        self.assertContains(resp_daily, "Action non autorisée")

        # Attempt close batch
        self.client.post(f"/lots/{self.batch.pk}/cloturer/")
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, Batch.Status.ACTIVE)

        # Attempt feed stock purchase
        self.client.post("/stocks/aliments/ajouter/", {
            "batch": self.batch.pk,
            "feed_type": FeedType.STARTER,
            "purchase_date": timezone.localdate().isoformat(),
            "bags_purchased": 5,
            "bag_weight_kg": "50.00",
            "unit_price": "20000.00",
        })
        self.assertFalse(FeedInventory.objects.filter(bags_purchased=5).exists())

        # Attempt new expense
        self.client.post("/depenses/nouvelle/", {
            "designation": "Dépense interdite",
            "amount": "15000.00",
            "date": timezone.localdate().isoformat(),
        })
        self.assertFalse(Expense.objects.filter(designation="Dépense interdite").exists())

        # Attempt new sale
        self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "date": timezone.localdate().isoformat(),
            "quantity_sold": 20,
            "unit_price": "3000.00",
        })
        self.assertFalse(Sale.objects.filter(quantity_sold=20).exists())

    def test_feed_purchase_retail_mode_creates_stock_and_expense(self):
        user = get_user_model().objects.create_user(username="retail_admin", password="password123", is_staff=True)
        self.client.force_login(user)

        # 1. Add 10 kg at 1,000 FCFA/kg = 10,000 FCFA
        resp = self.client.post("/stocks/aliments/ajouter/", {
            "batch": self.batch.pk,
            "feed_type": FeedType.STARTER,
            "purchase_date": timezone.localdate().isoformat(),
            "purchase_mode": "retail",
            "quantity_kg": "10.00",
            "unit_price": "1000.00",
            "supplier": "Boutique du Coin",
            "notes": "10kg au détail",
        })
        self.assertEqual(resp.status_code, 302)

        inventory = FeedInventory.objects.get(supplier="Boutique du Coin")
        self.assertEqual(inventory.purchase_mode, FeedInventory.PurchaseMode.RETAIL)
        self.assertEqual(inventory.quantity_kg, Decimal("10.00"))
        self.assertEqual(inventory.total_weight_kg, Decimal("10.00"))
        self.assertEqual(inventory.total_cost, Decimal("10000.00"))
        self.assertIsNotNone(inventory.expense)

        expense = inventory.expense
        self.assertEqual(expense.amount, Decimal("10000.00"))
        self.assertIn("10.0 kg", expense.designation)
        self.assertIn("Boutique du Coin", expense.designation)

        summary = FeedInventory.stock_summary()[FeedType.STARTER]
        self.assertGreaterEqual(summary["remaining_kg"], Decimal("10.00"))

    def test_expense_creation_with_aliment_syncs_to_stock_retail_and_bags(self):
        from .models import ExpenseCategory
        user = get_user_model().objects.create_user(username="exp_admin", password="password123", is_staff=True)
        self.client.force_login(user)

        cat_aliment, _ = ExpenseCategory.objects.get_or_create(name="Aliment", defaults={"useful_life_months": 1})

        # Test retail sync from Dépenses
        resp_retail = self.client.post("/depenses/nouvelle/", {
            "batch": self.batch.pk,
            "category": cat_aliment.pk,
            "date": timezone.localdate().isoformat(),
            "designation": "10kg aliment croissance au marché",
            "amount": "10000.00",
            "feed_type": FeedType.GROWER,
            "feed_purchase_mode": "retail",
            "feed_quantity_kg": "10.00",
            "feed_supplier": "Marché central",
        })
        self.assertEqual(resp_retail.status_code, 302)

        exp_retail = Expense.objects.get(designation="10kg aliment croissance au marché")
        self.assertTrue(hasattr(exp_retail, "feed_inventory"))
        inv_retail = exp_retail.feed_inventory
        self.assertEqual(inv_retail.feed_type, FeedType.GROWER)
        self.assertEqual(inv_retail.purchase_mode, "retail")
        self.assertEqual(inv_retail.quantity_kg, Decimal("10.00"))
        self.assertEqual(inv_retail.unit_price, Decimal("1000.00"))

        summary_grower = FeedInventory.stock_summary()[FeedType.GROWER]
        self.assertEqual(summary_grower["remaining_kg"], Decimal("10.00"))

        # Test bags sync from Dépenses
        resp_bags = self.client.post("/depenses/nouvelle/", {
            "batch": self.batch.pk,
            "category": cat_aliment.pk,
            "date": timezone.localdate().isoformat(),
            "designation": "2 sacs aliment finition",
            "amount": "40000.00",
            "feed_type": FeedType.FINISHER,
            "feed_purchase_mode": "bags",
            "feed_bags_purchased": 2,
            "feed_bag_weight_kg": "50.00",
            "feed_supplier": "Fournisseur Pro",
        })
        self.assertEqual(resp_bags.status_code, 302)

        exp_bags = Expense.objects.get(designation="2 sacs aliment finition")
        self.assertTrue(hasattr(exp_bags, "feed_inventory"))
        inv_bags = exp_bags.feed_inventory
        self.assertEqual(inv_bags.feed_type, FeedType.FINISHER)
        self.assertEqual(inv_bags.bags_purchased, 2)
        self.assertEqual(inv_bags.bag_weight_kg, Decimal("50.00"))
        self.assertEqual(inv_bags.unit_price, Decimal("20000.00"))

        summary_finisher = FeedInventory.stock_summary()[FeedType.FINISHER]
        self.assertEqual(summary_finisher["remaining_kg"], Decimal("100.00"))

        # Test expense deletion cleans up linked stock
        resp_delete = self.client.post(f"/depenses/{exp_retail.pk}/supprimer/")
        self.assertEqual(resp_delete.status_code, 302)
        self.assertFalse(FeedInventory.objects.filter(pk=inv_retail.pk).exists())
        self.assertEqual(FeedInventory.stock_summary()[FeedType.GROWER]["remaining_kg"], Decimal("0.00"))


class FeedFormulationAndPreparationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser("admin_prep", "admin@test.com", "pass1234")
        self.client.force_login(self.admin)
        self.batch = Batch.objects.create(
            name="Lot Provende #1",
            start_date=timezone.localdate() - timedelta(days=15),
            initial_quantity=500,
            unit_cost_chick=Decimal("500.00"),
        )
        self.formula = FeedFormula.objects.create(
            name="Formule Test 300kg",
            feed_type=FeedType.GROWER,
            target_total_kg=Decimal("300.00"),
            commercial_bag_reference_price=Decimal("18000.00"),
        )
        FeedFormulaItem.objects.create(formula=self.formula, ingredient_name="Maïs", quantity=Decimal("180"), unit="kg", default_unit_cost=Decimal("200"), order=1)
        FeedFormulaItem.objects.create(formula=self.formula, ingredient_name="Soja", quantity=Decimal("60"), unit="kg", default_unit_cost=Decimal("600"), order=2)
        FeedFormulaItem.objects.create(formula=self.formula, ingredient_name="Lysine", quantity=Decimal("0.450"), unit="kg", default_unit_cost=Decimal("5000"), order=3)

    def test_formula_properties(self):
        # 180*200 + 60*600 + 0.45*5000 = 36000 + 36000 + 2250 = 74250
        self.assertEqual(self.formula.items.count(), 3)
        self.assertEqual(self.formula.theoretical_total_cost, Decimal("74250.00"))
        self.assertEqual(self.formula.theoretical_cost_per_kg, Decimal("247.50"))

    def test_feed_preparation_creation_and_synchronization(self):
        # Post preparation: Mais and Soja bought today, Lysine from existing stock (0 F)
        post_data = {
            "batch": self.batch.pk,
            "formula": self.formula.pk,
            "feed_type": FeedType.GROWER,
            "date": timezone.localdate().isoformat(),
            "total_produced_kg": "300.00",
            "milling_cost": "1500.00",
            "commercial_bag_reference_price": "18000.00",
            "notes": "Session test provende",
            # Items arrays
            "item_name[]": ["Maïs", "Soja", "Lysine"],
            "item_recipe_qty[]": ["180", "60", "0.450"],
            "item_recipe_unit[]": ["kg", "kg", "kg"],
            "item_purchased[]": ["1", "1", "0"],
            "item_desc[]": ["180 kg", "60 kg", "Pris sur réserve existante"],
            "item_cost[]": ["36000", "36000", "0"],
        }
        resp = self.client.post("/provende/preparer/", post_data)
        self.assertEqual(resp.status_code, 302)

        prep = FeedPreparation.objects.get(batch=self.batch)
        # Total cost: 36000 + 36000 + 0 + 1500 = 73500 FCFA
        self.assertEqual(prep.total_cost, Decimal("73500.00"))
        self.assertEqual(prep.items.count(), 3)
        self.assertEqual(prep.cost_per_kg, Decimal("245.00"))
        self.assertEqual(prep.cost_per_50kg_bag, Decimal("12250.00"))

        # Commercial equivalent = (300 / 50) * 18000 = 108000 FCFA
        self.assertEqual(prep.commercial_cost_equivalent, Decimal("108000.00"))
        # Savings = 108000 - 73500 = 34500 FCFA
        self.assertEqual(prep.savings_amount, Decimal("34500.00"))

        # Verify global expense created
        self.assertIsNotNone(prep.expense)
        exp = prep.expense
        self.assertEqual(exp.amount, Decimal("73500.00"))
        self.assertEqual(exp.category.name, "Aliment")
        self.assertIn("Fabrication provende Croissance", exp.designation)

        # Verify feed inventory created
        self.assertIsNotNone(prep.feed_inventory)
        inv = prep.feed_inventory
        self.assertEqual(inv.quantity_kg, Decimal("300.00"))
        self.assertEqual(inv.feed_type, FeedType.GROWER)

        # Verify stock summary has +300 kg
        stock = FeedInventory.stock_summary()[FeedType.GROWER]
        self.assertEqual(stock["remaining_kg"], Decimal("300.00"))

        # Verify deletion cascades cleanly
        prep_pk = prep.pk
        exp_pk = exp.pk
        inv_pk = inv.pk
        resp_del = self.client.post(f"/provende/preparations/{prep_pk}/supprimer/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(FeedPreparation.objects.filter(pk=prep_pk).exists())
        self.assertFalse(Expense.objects.filter(pk=exp_pk).exists())
        self.assertFalse(FeedInventory.objects.filter(pk=inv_pk).exists())

    def test_feed_preparation_edit_and_synchronization(self):
        # 1. Create initial preparation
        prep = FeedPreparation.objects.create(
            batch=self.batch,
            formula=self.formula,
            feed_type=FeedType.GROWER,
            date=timezone.localdate(),
            total_produced_kg=Decimal("300.00"),
            milling_cost=Decimal("1500.00"),
            commercial_bag_reference_price=Decimal("18000.00"),
            total_cost=Decimal("73500.00"),
        )
        FeedPreparationItem.objects.create(
            preparation=prep,
            ingredient_name="Maïs",
            recipe_quantity=Decimal("180.00"),
            recipe_unit="kg",
            purchased_today=True,
            purchase_cost=Decimal("36000.00"),
            order=1,
        )
        cat_feed, _ = ExpenseCategory.objects.get_or_create(name="Aliment")
        expense = Expense.objects.create(
            batch=self.batch,
            category=cat_feed,
            date=prep.date,
            designation="Fabrication provende",
            amount=Decimal("73500.00"),
        )
        feed_inv = FeedInventory.objects.create(
            batch=self.batch,
            expense=expense,
            feed_type=FeedType.GROWER,
            purchase_mode=FeedInventory.PurchaseMode.RETAIL,
            purchase_date=prep.date,
            quantity_kg=Decimal("300.00"),
            unit_price=Decimal("245.00"),
        )
        prep.expense = expense
        prep.feed_inventory = feed_inv
        prep.save()

        # 2. GET the edit page
        resp_get = self.client.get(f"/provende/preparations/{prep.pk}/modifier/")
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "Modifier la fabrication")
        self.assertContains(resp_get, "Maïs")

        # 3. POST modification: change quantity to 400 kg, milling cost to 2000, modify ingredients
        edit_data = {
            "batch": self.batch.pk,
            "formula": self.formula.pk,
            "feed_type": FeedType.FINISHER,
            "date": timezone.localdate().isoformat(),
            "total_produced_kg": "400.00",
            "milling_cost": "2000.00",
            "commercial_bag_reference_price": "18500.00",
            "notes": "Session modifiée avec succès",
            "item_name[]": ["Maïs broyé", "Concentré chair"],
            "item_recipe_qty[]": ["250", "150"],
            "item_recipe_unit[]": ["kg", "kg"],
            "item_purchased[]": ["1", "1"],
            "item_desc[]": ["5 sacs", "3 sacs"],
            "item_cost[]": ["50000", "40000"],
        }
        resp_post = self.client.post(f"/provende/preparations/{prep.pk}/modifier/", edit_data)
        self.assertEqual(resp_post.status_code, 302)

        prep.refresh_from_db()
        # New cost = 50000 + 40000 + 2000 = 92000 FCFA
        self.assertEqual(prep.total_cost, Decimal("92000.00"))
        self.assertEqual(prep.total_produced_kg, Decimal("400.00"))
        self.assertEqual(prep.feed_type, FeedType.FINISHER)
        self.assertEqual(prep.notes, "Session modifiée avec succès")
        self.assertEqual(prep.items.count(), 2)

        # Verify linked expense was updated
        expense.refresh_from_db()
        self.assertEqual(expense.amount, Decimal("92000.00"))
        self.assertIn("Finition", expense.designation)
        self.assertIn("400 kg", expense.designation)

        # Verify linked inventory was updated
        feed_inv.refresh_from_db()
        self.assertEqual(feed_inv.quantity_kg, Decimal("400.00"))
        self.assertEqual(feed_inv.feed_type, FeedType.FINISHER)
        self.assertEqual(feed_inv.unit_price, Decimal("230.00"))

        # Verify stock purchase edit redirects directly to preparation edit
        resp_stock_edit = self.client.get(f"/stocks/aliments/{feed_inv.pk}/modifier/")
        self.assertRedirects(resp_stock_edit, f"/provende/preparations/{prep.pk}/modifier/")

    def test_sale_create_edit_and_delete(self):
        # 1. Create a sale of 20 birds at 2500 FCFA
        sale_date = timezone.localdate().isoformat()
        resp_create = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "date": sale_date,
            "quantity_sold": 20,
            "total_weight_kg": "42.50",
            "unit_price": "2500.00",
            "customer_name": "Client Initial",
            "payment_status": Sale.PaymentStatus.CREDIT,
            "notes": "Avance reçue",
        })
        self.assertEqual(resp_create.status_code, 302)
        sale = Sale.objects.get(batch=self.batch, customer_name="Client Initial")
        self.assertEqual(sale.quantity_sold, 20)
        self.assertEqual(sale.total_amount, Decimal("50000.00"))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_stock, 480)

        # 2. Verify edit and delete links on sales list
        resp_list = self.client.get("/ventes/")
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, f"/ventes/{sale.pk}/modifier/")
        self.assertContains(resp_list, f"/ventes/{sale.pk}/supprimer/")

        # 3. Edit the sale (increase quantity to 30, change price to 2600, mark as paid)
        # Note: passing old total_amount to ensure it recalculates when qty/price changes
        resp_edit_get = self.client.get(f"/ventes/{sale.pk}/modifier/")
        self.assertEqual(resp_edit_get.status_code, 200)
        self.assertContains(resp_edit_get, "Modifier la vente")

        resp_edit_post = self.client.post(f"/ventes/{sale.pk}/modifier/", {
            "batch": self.batch.pk,
            "date": sale_date,
            "quantity_sold": 30,
            "total_weight_kg": "65.00",
            "unit_price": "2600.00",
            "total_amount": "50000.00",
            "customer_name": "Client Modifié",
            "payment_status": Sale.PaymentStatus.PAID,
            "notes": "Soldé intégralement",
        })
        self.assertEqual(resp_edit_post.status_code, 302)
        sale.refresh_from_db()
        self.assertEqual(sale.quantity_sold, 30)
        self.assertEqual(sale.unit_price, Decimal("2600.00"))
        self.assertEqual(sale.total_amount, Decimal("78000.00"))
        self.assertEqual(sale.customer_name, "Client Modifié")
        self.assertEqual(sale.payment_status, Sale.PaymentStatus.PAID)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_stock, 470)

        # 4. Delete the sale
        resp_del = self.client.post(f"/ventes/{sale.pk}/supprimer/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_stock, 500)

    def test_giblets_sale_adds_revenue_without_reducing_chicken_stock(self):
        sale_date = timezone.localdate().isoformat()
        # 1. Sell all 500 chickens at 2500 FCFA = 1,250,000 FCFA
        resp_chickens = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.CHICKEN,
            "date": sale_date,
            "quantity_sold": 500,
            "unit_price": "2500.00",
            "customer_name": "Grossiste Volaille",
            "payment_status": Sale.PaymentStatus.PAID,
        })
        self.assertEqual(resp_chickens.status_code, 302)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.sold_count, 500)
        self.assertEqual(self.batch.current_stock, 0)

        # 2. Even with 0 chickens remaining in stock, sell 10 mixed giblet packs (gésiers, cœurs, foies) at 1500 FCFA = 15,000 FCFA
        resp_giblets = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.GIBLETS,
            "date": sale_date,
            "quantity_sold": 10,
            "total_weight_kg": "12.50",
            "unit_price": "1500.00",
            "customer_name": "Restaurant Abats",
            "payment_status": Sale.PaymentStatus.PAID,
            "notes": "Gésiers, cœurs et foies mélangés",
        })
        self.assertEqual(resp_giblets.status_code, 302)

        # Verify chicken stock and sold_count are untouched (still 500 sold, 0 remaining)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.sold_count, 500)
        self.assertEqual(self.batch.current_stock, 0)

        # Verify revenue includes both chicken sales (1,250,000) and giblet sales (15,000) = 1,265,000 FCFA
        fin = batch_financials(self.batch)
        self.assertEqual(fin["chicken_revenue"], Decimal("1250000.00"))
        self.assertEqual(fin["giblets_revenue"], Decimal("15000.00"))
        self.assertEqual(fin["byproduct_revenue"], Decimal("15000.00"))
        self.assertEqual(fin["revenue"], Decimal("1265000.00"))

        # Verify sales list view and filtering by sale_type=giblets
        resp_list = self.client.get("/ventes/?sale_type=giblets")
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, "Restaurant Abats")
        self.assertNotContains(resp_list, "Grossiste Volaille")

        # 3. Sell giblets by weight in kg (e.g. 1.5 kg at 2000 FCFA/kg = 3000 FCFA, omitting quantity_sold)
        resp_giblets_kg = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.GIBLETS,
            "date": sale_date,
            "total_weight_kg": "1.50",
            "unit_price": "2000",
            "customer_name": "Client Abats 1.5kg",
            "payment_status": Sale.PaymentStatus.PAID,
        })
        self.assertEqual(resp_giblets_kg.status_code, 302)
        giblet_sale_kg = Sale.objects.get(batch=self.batch, customer_name="Client Abats 1.5kg")
        self.assertEqual(giblet_sale_kg.total_weight_kg, Decimal("1.50"))
        self.assertEqual(giblet_sale_kg.unit_price, Decimal("2000.00"))
        self.assertEqual(giblet_sale_kg.total_amount, Decimal("3000.00"))

        # 4. Add a credit sale and verify paid_revenue vs pending_revenue in sale_list
        self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.GIBLETS,
            "date": sale_date,
            "total_weight_kg": "2.00",
            "unit_price": "2000",
            "customer_name": "Client Abats Crédit",
            "payment_status": Sale.PaymentStatus.CREDIT,
        })
        resp_all = self.client.get("/ventes/")
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.context["paid_revenue"], Decimal("1268000.00"))
        self.assertEqual(resp_all.context["pending_revenue"], Decimal("4000.00"))
        self.assertEqual(resp_all.context["total_revenue"], Decimal("1272000.00"))

    def test_treasury_caisse_and_multi_lender_expense_tracking(self):
        today_str = timezone.localdate().isoformat()
        cat_aliment, _ = ExpenseCategory.objects.get_or_create(name="Aliment")
        cat_divers, _ = ExpenseCategory.objects.get_or_create(name="Divers")

        # 1. Record the 4 paid sales from the user's scenario: 27500 + 24000 + 1600 + 2000 = 55100 FCFA
        for amt in [Decimal("27500.00"), Decimal("24000.00"), Decimal("1600.00"), Decimal("2000.00")]:
            Sale.objects.create(
                batch=self.batch,
                sale_type=Sale.SaleType.GIBLETS,
                date=timezone.localdate(),
                quantity_sold=1,
                unit_price=amt,
                total_amount=amt,
                payment_status=Sale.PaymentStatus.PAID,
            )

        # 2. Record two expenses of 2000 FCFA and 2000 FCFA taken from the cash box (Caisse)
        for i in (1, 2):
            self.client.post("/depenses/nouvelle/", {
                "batch": self.batch.pk,
                "category": cat_divers.pk,
                "date": today_str,
                "designation": f"Petite dépense caisse #{i}",
                "amount": "2000.00",
                "funding_source[]": ["cash"],
                "funding_lender[]": ["Gérant"],
                "funding_amount[]": ["2000.00"],
            })

        # 3. Record a 500,000 FCFA expense split across 3 lenders: A (100,000), B (200,000), C (200,000)
        exp_500k = Expense.objects.create(
            batch=self.batch,
            category=cat_aliment,
            date=timezone.localdate(),
            designation="Fabrication provende 500 000 F",
            amount=Decimal("500000.00"),
        )
        resp_tag = self.client.post(f"/finances/depenses/{exp_500k.pk}/etiqueter/", {
            "funding_source[]": ["loan", "loan", "loan"],
            "funding_lender[]": ["A", "B", "C"],
            "funding_amount[]": ["100000", "200000", "200000"],
        })
        self.assertEqual(resp_tag.status_code, 302)

        # 4. Verify Treasury (Caisse) and Lenders Summary on /finances/
        resp_fin = self.client.get("/finances/")
        self.assertEqual(resp_fin.status_code, 200)
        summary = resp_fin.context["summary"]

        # Paid sales = 55,100 FCFA; taken from cash = 4,000 FCFA -> Remaining in cash = 51,100 FCFA!
        self.assertEqual(summary["paid_sales_total"], Decimal("55100.00"))
        self.assertEqual(summary["cash_expenses_total"], Decimal("4000.00"))
        self.assertEqual(summary["cash_balance"], Decimal("51100.00"))

        # Borrowed = 500,000 FCFA across A (100k), B (200k), C (200k)
        self.assertEqual(summary["total_borrowed"], Decimal("500000.00"))
        self.assertEqual(summary["total_remaining_debt"], Decimal("500000.00"))
        lenders_by_name = {item["name"]: item for item in summary["lenders_breakdown"]}
        self.assertEqual(lenders_by_name["A"]["remaining"], Decimal("100000.00"))
        self.assertEqual(lenders_by_name["B"]["remaining"], Decimal("200000.00"))
        self.assertEqual(lenders_by_name["C"]["remaining"], Decimal("200000.00"))

        # 5. Filter by lender A
        resp_lender_a = self.client.get("/finances/?lender=A")
        self.assertEqual(resp_lender_a.status_code, 200)
        self.assertEqual(resp_lender_a.context["selected_lender_summary"]["remaining"], Decimal("100000.00"))

        # 6. Reimburse lender A (outside cash box) and check remaining debt drops to 400,000 FCFA
        self.client.post("/finances/preteurs/rembourser/", {
            "lender_name": "A",
            "from_cash": "0",
        })
        resp_after = self.client.get("/finances/")
        summary_after = resp_after.context["summary"]
        self.assertEqual(summary_after["total_repaid"], Decimal("100000.00"))
        self.assertEqual(summary_after["total_remaining_debt"], Decimal("400000.00"))
        self.assertEqual(summary_after["cash_balance"], Decimal("51100.00"))

    def test_partial_bird_payment_22_of_40_and_subsequent_update_impacts_finances(self):
        today_str = timezone.localdate().isoformat()

        # 1. Customer orders 40 birds at 2500 FCFA (total 100,000 FCFA), but only pays for 22 birds (55,000 FCFA)
        resp_create = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.CHICKEN,
            "date": today_str,
            "quantity_sold": 40,
            "unit_price": "2500",
            "customer_name": "Client 40 Sujets",
            "payment_status": Sale.PaymentStatus.PARTIAL,
            "quantity_paid": 22,
        })
        self.assertEqual(resp_create.status_code, 302)
        sale = Sale.objects.get(batch=self.batch, customer_name="Client 40 Sujets")
        self.assertEqual(sale.quantity_sold, 40)
        self.assertEqual(sale.quantity_paid, 22)
        self.assertEqual(sale.quantity_unpaid, 18)
        self.assertEqual(sale.payment_status, Sale.PaymentStatus.PARTIAL)
        self.assertEqual(sale.total_amount, Decimal("100000.00"))
        self.assertEqual(sale.effective_amount_paid, Decimal("55000.00"))
        self.assertEqual(sale.remaining_amount_due, Decimal("45000.00"))

        # Verify Sales page KPIs
        resp_sales = self.client.get("/ventes/")
        self.assertEqual(resp_sales.context["total_revenue"], Decimal("100000.00"))
        self.assertEqual(resp_sales.context["paid_revenue"], Decimal("55000.00"))
        self.assertEqual(resp_sales.context["pending_revenue"], Decimal("45000.00"))
        self.assertEqual(resp_sales.context["total_paid_birds"], 22)
        self.assertEqual(resp_sales.context["total_unpaid_birds"], 18)

        # Verify Finances treasury balance reflects the 22 paid birds (55,000 FCFA)
        resp_fin = self.client.get("/finances/")
        self.assertEqual(resp_fin.context["summary"]["paid_sales_total"], Decimal("55000.00"))
        self.assertEqual(resp_fin.context["summary"]["pending_sales_total"], Decimal("45000.00"))
        self.assertEqual(resp_fin.context["summary"]["cash_balance"], Decimal("55000.00"))

        # 2. Later, the money for the remaining 18 birds arrives -> user edits the sale to quantity_paid=40
        resp_edit = self.client.post(f"/ventes/{sale.pk}/modifier/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.CHICKEN,
            "date": today_str,
            "quantity_sold": 40,
            "unit_price": "2500",
            "total_amount": "100000.00",
            "customer_name": "Client 40 Sujets",
            "payment_status": Sale.PaymentStatus.PARTIAL,
            "quantity_paid": 40,
            "amount_paid": "55000.00",
        })
        self.assertEqual(resp_edit.status_code, 302)
        sale.refresh_from_db()
        self.assertEqual(sale.payment_status, Sale.PaymentStatus.PAID)
        self.assertEqual(sale.quantity_paid, 40)
        self.assertEqual(sale.quantity_unpaid, 0)
        self.assertEqual(sale.effective_amount_paid, Decimal("100000.00"))
        self.assertEqual(sale.remaining_amount_due, Decimal("0.00"))

        # Verify Finances treasury balance immediately updated to 100,000 FCFA!
        resp_fin_after = self.client.get("/finances/")
        self.assertEqual(resp_fin_after.context["summary"]["paid_sales_total"], Decimal("100000.00"))
        self.assertEqual(resp_fin_after.context["summary"]["pending_sales_total"], Decimal("0.00"))
        self.assertEqual(resp_fin_after.context["summary"]["cash_balance"], Decimal("100000.00"))

    def test_daily_entry_can_target_older_batch_when_newer_batch_exists(self):
        # Create a newer batch ("Lot Novembre 2026") while self.batch is older ("Lot Octobre 2026")
        newer_batch = Batch.objects.create(
            name="Lot Novembre 2026",
            start_date=timezone.localdate(),
            initial_quantity=300,
            unit_cost_chick=Decimal("600.00"),
        )
        entry_date = timezone.localdate() - timedelta(days=2)

        # 1. GET /journal/?batch=<older_batch.pk> loads the older batch, not the newer batch
        resp_get = self.client.get(f"/journal/?batch={self.batch.pk}&date={entry_date.isoformat()}")
        self.assertEqual(resp_get.status_code, 200)
        self.assertEqual(resp_get.context["batch"].pk, self.batch.pk)

        # 2. POST daily entry targeting older batch
        resp_post = self.client.post("/journal/", {
            "batch": self.batch.pk,
            "date": entry_date.isoformat(),
            "mortality_count": 3,
            "cause_suspected": Mortality.Cause.UNKNOWN,
            "grower_kg": "25.00",
        })
        self.assertEqual(resp_post.status_code, 302)
        self.assertIn(f"batch={self.batch.pk}", resp_post.url)

        # Verify mortality and feed consumption were recorded on older batch (self.batch) and NOT on newer_batch
        self.assertEqual(Mortality.objects.get(batch=self.batch, date=entry_date).count, 3)
        self.assertFalse(Mortality.objects.filter(batch=newer_batch, date=entry_date).exists())
        self.assertEqual(
            FeedConsumption.objects.get(batch=self.batch, date=entry_date, feed_type=FeedType.GROWER).kg_consumed,
            Decimal("25.00"),
        )

    def test_free_feed_stock_purchase_with_zero_unit_price(self):
        # Record 3 bags of 50 kg received for free (unit_price = 0)
        resp = self.client.post("/stocks/aliments/ajouter/", {
            "batch": self.batch.pk,
            "feed_type": FeedType.STARTER,
            "purchase_date": timezone.localdate().isoformat(),
            "purchase_mode": FeedInventory.PurchaseMode.BAGS,
            "bags_purchased": 3,
            "bag_weight_kg": "50.00",
            "unit_price": "0",
            "supplier": "Don / Bonus Fournisseur",
            "notes": "3 sacs offerts gratuitement",
        })
        self.assertEqual(resp.status_code, 302)
        inv = FeedInventory.objects.get(supplier="Don / Bonus Fournisseur")
        self.assertEqual(inv.unit_price, Decimal("0.00"))
        self.assertEqual(inv.total_cost, Decimal("0.00"))
        self.assertEqual(inv.total_weight_kg, Decimal("150.00"))
        self.assertIsNone(inv.expense)
        self.assertEqual(FeedInventory.stock_summary()[FeedType.STARTER]["remaining_kg"], Decimal("150.00"))

    def test_stocks_view_filters_by_batch_without_mixing_batches(self):
        batch_oct = self.batch
        batch_nov = Batch.objects.create(
            name="Lot Novembre 2026 Stock",
            start_date=timezone.localdate(),
            initial_quantity=300,
            unit_cost_chick=Decimal("600.00"),
        )
        # Purchase 100 kg starter for October batch and 250 kg starter for November batch
        FeedInventory.objects.create(
            batch=batch_oct,
            feed_type=FeedType.STARTER,
            purchase_date=batch_oct.start_date,
            purchase_mode=FeedInventory.PurchaseMode.BAGS,
            bags_purchased=2,
            bag_weight_kg=Decimal("50.00"),
            unit_price=Decimal("20000.00"),
            supplier="Fournisseur Octobre",
        )
        FeedInventory.objects.create(
            batch=batch_nov,
            feed_type=FeedType.STARTER,
            purchase_date=batch_nov.start_date,
            purchase_mode=FeedInventory.PurchaseMode.BAGS,
            bags_purchased=5,
            bag_weight_kg=Decimal("50.00"),
            unit_price=Decimal("20000.00"),
            supplier="Fournisseur Novembre",
        )

        # 1. Filter stocks by October batch -> only 100 kg starter & Fournisseur Octobre
        resp_oct = self.client.get(f"/stocks/?batch={batch_oct.pk}")
        self.assertEqual(resp_oct.status_code, 200)
        self.assertEqual(resp_oct.context["feed_stock"][FeedType.STARTER]["remaining_kg"], Decimal("100.00"))
        self.assertContains(resp_oct, "Fournisseur Octobre")
        self.assertNotContains(resp_oct, "Fournisseur Novembre")

        # 2. Filter stocks by November batch -> only 250 kg starter & Fournisseur Novembre
        resp_nov = self.client.get(f"/stocks/?batch={batch_nov.pk}")
        self.assertEqual(resp_nov.status_code, 200)
        self.assertEqual(resp_nov.context["feed_stock"][FeedType.STARTER]["remaining_kg"], Decimal("250.00"))
        self.assertContains(resp_nov, "Fournisseur Novembre")
        self.assertNotContains(resp_nov, "Fournisseur Octobre")

    def test_chicken_sale_by_kilo_with_and_without_bird_count(self):
        sale_date = timezone.localdate().isoformat()
        initial_stock = self.batch.current_stock

        # 1. Sell 20 kg of chicken at 2200 FCFA/kg with optional bird count = 10 birds -> total 44,000 FCFA
        resp_kg_with_birds = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.CHICKEN,
            "pricing_mode": Sale.PricingMode.KG,
            "date": sale_date,
            "total_weight_kg": "20",
            "unit_price": "2200",
            "quantity_sold": "10",
            "customer_name": "Boucherie Kilo 10 Sujets",
            "payment_status": Sale.PaymentStatus.PAID,
        })
        self.assertEqual(resp_kg_with_birds.status_code, 302)
        sale1 = Sale.objects.get(batch=self.batch, customer_name="Boucherie Kilo 10 Sujets")
        self.assertEqual(sale1.pricing_mode, Sale.PricingMode.KG)
        self.assertEqual(sale1.total_weight_kg, Decimal("20.00"))
        self.assertEqual(sale1.unit_price, Decimal("2200.00"))
        self.assertEqual(sale1.total_amount, Decimal("44000.00"))
        self.assertEqual(sale1.quantity_sold, 10)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_stock, initial_stock - 10)

        # 2. Sell 15.5 kg of chicken at 2000 FCFA/kg WITHOUT entering bird count (optional!) -> total 31,000 FCFA
        resp_kg_no_birds = self.client.post("/ventes/nouvelle/", {
            "batch": self.batch.pk,
            "sale_type": Sale.SaleType.CHICKEN,
            "pricing_mode": Sale.PricingMode.KG,
            "date": sale_date,
            "total_weight_kg": "15.5",
            "unit_price": "2000",
            "quantity_sold": "",
            "customer_name": "Client Kilo Sans Sujets",
            "payment_status": Sale.PaymentStatus.PARTIAL,
            "amount_paid": "15000",
        })
        self.assertEqual(resp_kg_no_birds.status_code, 302)
        sale2 = Sale.objects.get(batch=self.batch, customer_name="Client Kilo Sans Sujets")
        self.assertEqual(sale2.pricing_mode, Sale.PricingMode.KG)
        self.assertEqual(sale2.total_weight_kg, Decimal("15.50"))
        self.assertEqual(sale2.total_amount, Decimal("31000.00"))
        self.assertEqual(sale2.quantity_sold, 0)
        self.assertEqual(sale2.payment_status, Sale.PaymentStatus.PARTIAL)
        self.assertEqual(sale2.effective_amount_paid, Decimal("15000.00"))
        self.assertEqual(sale2.remaining_amount_due, Decimal("16000.00"))
        # Stock did not change further because bird count was omitted
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.current_stock, initial_stock - 10)

        # 3. Verify sales list displays FCFA/kg and bird count cleanly
        resp_list = self.client.get("/ventes/")
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, "Boucherie Kilo 10 Sujets")
        self.assertContains(resp_list, "Client Kilo Sans Sujets")
        self.assertContains(resp_list, "/kg")

    def test_each_batch_has_its_own_isolated_finances(self):
        batch_oct = self.batch
        batch_nov = Batch.objects.create(
            name="Lot Novembre Finances",
            start_date=timezone.localdate(),
            initial_quantity=200,
            unit_cost_chick=Decimal("0.00"),
        )
        cat_divers, _ = ExpenseCategory.objects.get_or_create(name="Divers")

        # Lot Octobre: 50,000 FCFA paid sale, 10,000 FCFA cash expense -> cash_balance = 40,000 FCFA, Lender "Paul" loaned 30,000 FCFA
        Sale.objects.create(
            batch=batch_oct,
            date=timezone.localdate(),
            quantity_sold=20,
            unit_price=Decimal("2500.00"),
            payment_status=Sale.PaymentStatus.PAID,
        )
        exp_oct_cash = Expense.objects.create(
            batch=batch_oct, category=cat_divers, date=timezone.localdate(),
            designation="Dépense caisse Octobre", amount=Decimal("10000.00"),
        )
        ExpenseFunding.objects.create(
            expense=exp_oct_cash, source_type=ExpenseFunding.SourceType.CASH, amount=Decimal("10000.00")
        )
        exp_oct_loan = Expense.objects.create(
            batch=batch_oct, category=cat_divers, date=timezone.localdate(),
            designation="Prêt Octobre Paul", amount=Decimal("30000.00"),
        )
        ExpenseFunding.objects.create(
            expense=exp_oct_loan, source_type=ExpenseFunding.SourceType.LOAN, lender_name="Paul", amount=Decimal("30000.00")
        )

        # Lot Novembre: 100,000 FCFA paid sale, 5,000 FCFA cash expense -> cash_balance = 95,000 FCFA, Lender "Marie" loaned 80,000 FCFA
        Sale.objects.create(
            batch=batch_nov,
            date=timezone.localdate(),
            quantity_sold=40,
            unit_price=Decimal("2500.00"),
            payment_status=Sale.PaymentStatus.PAID,
        )
        exp_nov_cash = Expense.objects.create(
            batch=batch_nov, category=cat_divers, date=timezone.localdate(),
            designation="Dépense caisse Novembre", amount=Decimal("5000.00"),
        )
        ExpenseFunding.objects.create(
            expense=exp_nov_cash, source_type=ExpenseFunding.SourceType.CASH, amount=Decimal("5000.00")
        )
        exp_nov_loan = Expense.objects.create(
            batch=batch_nov, category=cat_divers, date=timezone.localdate(),
            designation="Prêt Novembre Marie", amount=Decimal("80000.00"),
        )
        ExpenseFunding.objects.create(
            expense=exp_nov_loan, source_type=ExpenseFunding.SourceType.LOAN, lender_name="Marie", amount=Decimal("80000.00")
        )

        # 1. Check Lot Octobre dedicated finances page (/lots/<pk>/finances/)
        resp_oct = self.client.get(f"/lots/{batch_oct.pk}/finances/")
        self.assertEqual(resp_oct.status_code, 200)
        self.assertEqual(resp_oct.context["summary"]["cash_balance"], Decimal("40000.00"))
        self.assertEqual(resp_oct.context["summary"]["total_remaining_debt"], Decimal("30000.00"))
        self.assertEqual([l["name"] for l in resp_oct.context["summary"]["lenders_breakdown"]], ["Paul"])
        self.assertContains(resp_oct, "Dépense caisse Octobre")
        self.assertNotContains(resp_oct, "Dépense caisse Novembre")

        # 2. Check Lot Novembre dedicated finances page (/lots/<pk>/finances/)
        resp_nov = self.client.get(f"/lots/{batch_nov.pk}/finances/")
        self.assertEqual(resp_nov.status_code, 200)
        self.assertEqual(resp_nov.context["summary"]["cash_balance"], Decimal("95000.00"))
        self.assertEqual(resp_nov.context["summary"]["total_remaining_debt"], Decimal("80000.00"))
        self.assertEqual([l["name"] for l in resp_nov.context["summary"]["lenders_breakdown"]], ["Marie"])
        self.assertContains(resp_nov, "Dépense caisse Novembre")
        self.assertNotContains(resp_nov, "Dépense caisse Octobre")

        # 3. Check global cumulative view (?batch=all)
        resp_all = self.client.get("/finances/?batch=all")
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.context["summary"]["cash_balance"], Decimal("135000.00"))
        self.assertEqual(resp_all.context["summary"]["total_remaining_debt"], Decimal("110000.00"))

    def test_backup_export_and_import_full_roundtrip(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        cat, _ = ExpenseCategory.objects.get_or_create(name="Divers")
        exp = Expense.objects.create(
            batch=self.batch, category=cat, date=timezone.localdate(),
            designation="Dépense à sauvegarder", amount=Decimal("12500.00"),
        )
        ExpenseFunding.objects.create(
            expense=exp, source_type=ExpenseFunding.SourceType.LOAN,
            lender_name="Prêteur Test", amount=Decimal("12500.00"),
        )
        Sale.objects.create(
            batch=self.batch, sale_type=Sale.SaleType.CHICKEN,
            pricing_mode=Sale.PricingMode.KG, date=timezone.localdate(),
            quantity_sold=5, total_weight_kg=Decimal("10.00"),
            unit_price=Decimal("2000.00"), customer_name="Client Sauvegarde",
            payment_status=Sale.PaymentStatus.PAID,
        )

        # 1. Export JSON via endpoint
        resp_export = self.client.get("/sauvegarde/exporter/")
        self.assertEqual(resp_export.status_code, 200)
        raw_json = resp_export.content

        # 2. Mutate / wipe data to simulate an empty or outdated remote DB
        Sale.objects.all().delete()
        ExpenseFunding.objects.all().delete()
        Expense.objects.all().delete()
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(Expense.objects.count(), 0)

        # 3. Import JSON via endpoint
        uploaded = SimpleUploadedFile("sauvegarde_test.json", raw_json, content_type="application/json")
        resp_import = self.client.post("/sauvegarde/importer/", {
            "backup_file": uploaded,
            "confirm_replace": "1",
        }, follow=True)
        self.assertEqual(resp_import.status_code, 200)
        self.assertContains(resp_import, "Synchronisation réussie")

        # 4. Verify exact data restored without duplicates
        self.assertEqual(Sale.objects.filter(customer_name="Client Sauvegarde").count(), 1)
        restored_sale = Sale.objects.get(customer_name="Client Sauvegarde")
        self.assertEqual(restored_sale.total_amount, Decimal("20000.00"))
        self.assertEqual(Expense.objects.filter(designation="Dépense à sauvegarder").count(), 1)
        self.assertEqual(ExpenseFunding.objects.filter(lender_name="Prêteur Test").count(), 1)

    def test_three_way_merge_handles_adds_edits_deletes_and_pk_collisions(self):
        from .backup import three_way_merge_records

        base = [
            {"model": "poulailler_core.batch", "pk": 1, "fields": {"name": "Lot 1"}},
            {"model": "poulailler_core.expensecategory", "pk": 1, "fields": {"name": "Divers"}},
            {"model": "poulailler_core.expense", "pk": 1, "fields": {"batch": 1, "category": 1, "designation": "Gardé", "amount": "1000.00"}},
            {"model": "poulailler_core.expense", "pk": 2, "fields": {"batch": 1, "category": 1, "designation": "À supprimer en local", "amount": "2000.00"}},
            {"model": "poulailler_core.expense", "pk": 3, "fields": {"batch": 1, "category": 1, "designation": "À modifier en ligne", "amount": "3000.00"}},
        ]
        # Local deletes Expense #2 and adds a new Expense #4 + Funding #10
        local = [
            {"model": "poulailler_core.batch", "pk": 1, "fields": {"name": "Lot 1"}},
            {"model": "poulailler_core.expensecategory", "pk": 1, "fields": {"name": "Divers"}},
            {"model": "poulailler_core.expense", "pk": 1, "fields": {"batch": 1, "category": 1, "designation": "Gardé", "amount": "1000.00"}},
            {"model": "poulailler_core.expense", "pk": 3, "fields": {"batch": 1, "category": 1, "designation": "À modifier en ligne", "amount": "3000.00"}},
            {"model": "poulailler_core.expense", "pk": 4, "fields": {"batch": 1, "category": 1, "designation": "Ajout Local", "amount": "4000.00"}},
            {"model": "poulailler_core.expensefunding", "pk": 10, "fields": {"expense": 4, "source_type": "cash", "amount": "4000.00"}},
        ]
        # Remote modifies Expense #3 AND simultaneously adds a new Expense #4 (PK collision!) + Funding #10 pointing to Remote Expense #4
        remote = [
            {"model": "poulailler_core.batch", "pk": 1, "fields": {"name": "Lot 1"}},
            {"model": "poulailler_core.expensecategory", "pk": 1, "fields": {"name": "Divers"}},
            {"model": "poulailler_core.expense", "pk": 1, "fields": {"batch": 1, "category": 1, "designation": "Gardé", "amount": "1000.00"}},
            {"model": "poulailler_core.expense", "pk": 2, "fields": {"batch": 1, "category": 1, "designation": "À supprimer en local", "amount": "2000.00"}},
            {"model": "poulailler_core.expense", "pk": 3, "fields": {"batch": 1, "category": 1, "designation": "Modifié En Ligne", "amount": "3500.00"}},
            {"model": "poulailler_core.expense", "pk": 4, "fields": {"batch": 1, "category": 1, "designation": "Ajout En Ligne", "amount": "5000.00"}},
            {"model": "poulailler_core.expensefunding", "pk": 10, "fields": {"expense": 4, "source_type": "loan", "lender_name": "B", "amount": "5000.00"}},
        ]

        merged, stats = three_way_merge_records(base, local, remote)
        merged_expenses = {r["pk"]: r["fields"] for r in merged if r["model"] == "poulailler_core.expense"}
        merged_fundings = [r for r in merged if r["model"] == "poulailler_core.expensefunding"]

        # Expense #2 deleted locally MUST stay deleted
        self.assertNotIn(2, merged_expenses)
        # Expense #3 modified remotely MUST have updated designation & amount
        self.assertEqual(merged_expenses[3]["designation"], "Modifié En Ligne")
        self.assertEqual(merged_expenses[3]["amount"], "3500.00")
        # BOTH Expense #4 (local) and Remote's colliding Expense #4 (remapped to #5) MUST exist!
        self.assertEqual(merged_expenses[4]["designation"], "Ajout Local")
        self.assertEqual(merged_expenses[5]["designation"], "Ajout En Ligne")
        # Both fundings MUST exist, and Remote's funding must now point to remapped Expense #5!
        self.assertEqual(len(merged_fundings), 2)
        remote_funding = next(f for f in merged_fundings if f["fields"].get("lender_name") == "B")
        self.assertEqual(remote_funding["fields"]["expense"], 5)
        self.assertEqual(stats["deleted_from_local"], 1)
        self.assertEqual(stats["updated_from_remote"], 1)
        self.assertEqual(stats["pk_collisions_remapped"], 2)

    def test_multi_lender_split_and_independent_partial_repayments(self):
        cat_aliment, _ = ExpenseCategory.objects.get_or_create(name="Aliment")
        # 1. Record 200,000 FCFA paid sale so we have cash in the cash box
        Sale.objects.create(
            batch=self.batch,
            date=timezone.localdate(),
            quantity_sold=80,
            unit_price=Decimal("2500.00"),
            payment_status=Sale.PaymentStatus.PAID,
        )
        # 2. Single expense of 169,250 FCFA split between Papi (100,000 F) and Papa (69,250 F) without duplicating the expense
        exp = Expense.objects.create(
            batch=self.batch,
            category=cat_aliment,
            date=timezone.localdate(),
            designation="Achat commun Papi & Papa",
            amount=Decimal("169250.00"),
        )
        resp_split = self.client.post(f"/finances/depenses/{exp.pk}/etiqueter/", {
            "funding_source[]": ["loan", "loan"],
            "funding_lender[]": ["Papi", "Papa"],
            "funding_amount[]": ["100000", "69250"],
        })
        self.assertEqual(resp_split.status_code, 302)
        # Still ONE single expense!
        self.assertEqual(Expense.objects.filter(designation="Achat commun Papi & Papa").count(), 1)
        self.assertEqual(exp.fundings.count(), 2)

        # 3. Settle 100% of Papa (69,250 F from caisse) while paying only a partial 40,000 F to Papi (25,000 F caisse + 15,000 F hors caisse)
        self.client.post("/finances/preteurs/rembourser/", {
            "lender_name": "Papa",
            "batch": str(self.batch.pk),
            "from_cash": "1",
        })
        self.client.post("/finances/preteurs/rembourser/", {
            "lender_name": "Papi",
            "batch": str(self.batch.pk),
            "amount_to_repay": "25000",
            "from_cash": "1",
        })
        self.client.post("/finances/preteurs/rembourser/", {
            "lender_name": "Papi",
            "batch": str(self.batch.pk),
            "amount_to_repay": "15000",
            "from_cash": "0",
        })

        # 4. Verify exact lender balances and cash box balance!
        resp_fin = self.client.get(f"/lots/{self.batch.pk}/finances/")
        summary = resp_fin.context["summary"]
        lenders = {l["name"]: l for l in summary["lenders_breakdown"]}

        # Papa: borrowed 69,250, repaid 69,250, remaining 0
        self.assertEqual(lenders["Papa"]["repaid"], Decimal("69250.00"))
        self.assertEqual(lenders["Papa"]["remaining"], Decimal("0.00"))

        # Papi: borrowed 100,000, repaid 40,000 (25k caisse + 15k hors caisse), remaining 60,000
        self.assertEqual(lenders["Papi"]["repaid"], Decimal("40000.00"))
        self.assertEqual(lenders["Papi"]["remaining"], Decimal("60000.00"))

        # Cash box: 200,000 sales - 69,250 (Papa caisse) - 25,000 (Papi caisse) = 105,750 FCFA!
        # (The 15,000 F hors caisse must NOT reduce the cash box!)
        self.assertEqual(summary["cash_repayments_total"], Decimal("94250.00"))
        self.assertEqual(summary["cash_balance"], Decimal("105750.00"))
        self.assertEqual(summary["total_remaining_debt"], Decimal("60000.00"))

    def test_selective_expense_repayment_for_lender(self):
        cat_aliment, _ = ExpenseCategory.objects.get_or_create(name="Aliment")
        Sale.objects.create(
            batch=self.batch, date=timezone.localdate(), quantity_sold=100,
            unit_price=Decimal("3000.00"), payment_status=Sale.PaymentStatus.PAID,
        )
        # Papi financed 3 distinct expenses: 50,000 F, 80,000 F, 40,000 F (total 170,000 F)
        e1 = Expense.objects.create(batch=self.batch, category=cat_aliment, date=timezone.localdate(), designation="Poussins", amount=Decimal("50000.00"))
        e2 = Expense.objects.create(batch=self.batch, category=cat_aliment, date=timezone.localdate(), designation="Aliment 1", amount=Decimal("80000.00"))
        e3 = Expense.objects.create(batch=self.batch, category=cat_aliment, date=timezone.localdate(), designation="Médicaments", amount=Decimal("40000.00"))
        f1 = ExpenseFunding.objects.create(expense=e1, source_type=ExpenseFunding.SourceType.LOAN, lender_name="Papi", amount=Decimal("50000.00"))
        f2 = ExpenseFunding.objects.create(expense=e2, source_type=ExpenseFunding.SourceType.LOAN, lender_name="Papi", amount=Decimal("80000.00"))
        f3 = ExpenseFunding.objects.create(expense=e3, source_type=ExpenseFunding.SourceType.LOAN, lender_name="Papi", amount=Decimal("40000.00"))

        # User picks ONLY e2 (partial 30,000 F out of 80,000 F) and e3 (full 40,000 F), leaving e1 untouched!
        resp = self.client.post("/finances/preteurs/rembourser/", {
            "mode": "selected",
            "lender_name": "Papi",
            "batch": str(self.batch.pk),
            "from_cash": "1",
            "selected_fundings[]": [str(f2.pk), str(f3.pk)],
            f"funding_pay_amount_{f2.pk}": "30000",
            f"funding_pay_amount_{f3.pk}": "40000",
        })
        self.assertEqual(resp.status_code, 302)

        f1.refresh_from_db()
        f2.refresh_from_db()
        f3.refresh_from_db()

        # e1 untouched (still 50,000 F due)
        self.assertEqual(f1.remaining_to_repay, Decimal("50000.00"))
        self.assertEqual(f1.source_type, ExpenseFunding.SourceType.LOAN)
        # e2 partially paid (30,000 F paid, 50,000 F remaining)
        self.assertEqual(f2.amount_repaid, Decimal("30000.00"))
        self.assertEqual(f2.remaining_to_repay, Decimal("50000.00"))
        self.assertEqual(f2.source_type, ExpenseFunding.SourceType.LOAN)
        # e3 fully settled (40,000 F paid, 0 F remaining)
        self.assertEqual(f3.amount_repaid, Decimal("40000.00"))
        self.assertEqual(f3.remaining_to_repay, Decimal("0.00"))
        self.assertEqual(f3.source_type, ExpenseFunding.SourceType.REPAID)

        # Total repaid to Papi = 70,000 F from caisse -> remaining due = 100,000 F, cash balance = 300,000 - 70,000 = 230,000 F
        resp_fin = self.client.get(f"/lots/{self.batch.pk}/finances/")
        summary = resp_fin.context["summary"]
        papi = next(l for l in summary["lenders_breakdown"] if l["name"] == "Papi")
        self.assertEqual(papi["repaid"], Decimal("70000.00"))
        self.assertEqual(papi["remaining"], Decimal("100000.00"))
        self.assertEqual(len(papi["open_fundings"]), 2)
        self.assertEqual(summary["cash_balance"], Decimal("230000.00"))






















