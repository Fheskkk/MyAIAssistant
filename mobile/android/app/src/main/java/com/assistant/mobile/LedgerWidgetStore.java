package com.assistant.mobile;

import android.content.Context;
import android.content.SharedPreferences;

/** Web 层发布的最近一次本月汇总；小部件不保存服务器地址或令牌。 */
final class LedgerWidgetStore {
    private static final String PREFS = "ledger_widget";
    private static final String KEY_MONTH = "month";
    private static final String KEY_EXPENSE = "expense_minor";
    private static final String KEY_INCOME = "income_minor";

    private LedgerWidgetStore() {
    }

    static void publish(Context context, String month, String expense, String income) {
        prefs(context).edit()
                .putString(KEY_MONTH, month == null ? "" : month)
                .putString(KEY_EXPENSE, expense == null ? "0" : expense)
                .putString(KEY_INCOME, income == null ? "0" : income)
                .apply();
    }

    static String month(Context context) {
        return prefs(context).getString(KEY_MONTH, "");
    }

    static long minor(Context context, String key) {
        try {
            return Long.parseLong(prefs(context).getString(key, "0"));
        } catch (NumberFormatException e) {
            return 0L;
        }
    }

    static long expense(Context context) {
        return minor(context, KEY_EXPENSE);
    }

    static long income(Context context) {
        return minor(context, KEY_INCOME);
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }
}
