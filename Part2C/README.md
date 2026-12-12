# CS 370 · Project 2, Part C · Sensitive Data Protection

The school management application now stores a student's outstanding tuition balance as authenticated ciphertext. Students can read their own balance. Administrators can read and update student balances. Faculty can see academic records for their assigned students and courses. The previous schema had no financial field, so this contribution adds one.

## 本地运行 / Run locally

Unzip the package and open a terminal in the `Part2C` folder next to this README. Use Python 3.11 or newer. On Windows PowerShell, run these commands in order.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r website/requirements.txt
.\.venv\Scripts\python.exe website/finance_key.py
.\.venv\Scripts\python.exe website/setup_demo.py
.\.venv\Scripts\python.exe website/run.py
```

On macOS or Linux, run `python3 -m venv .venv` and use `.venv/bin/python` for the remaining commands. Setup prompts for a new local demo password twice. Choose at least 12 characters. The five synthetic accounts in the fresh demo database share this password. Restart later with just `website/run.py` using the same environment and key.

打开 [本地登录页](http://127.0.0.1:5000/)。保持终端运行，登录时使用你在 `setup_demo.py` 里设置的密码。密钥只需要创建一次。命令行显示密钥已存在时，继续使用原密钥即可。

| Fictional account | Demonstration role |
|---|---|
| `student3@example.test` | Student One, owns the USD 1278.45 balance |
| `student4@example.test` | Student Two, owns a separate USD 649.20 balance |
| `faculty2@example.test` | Faculty One, assigned to Student One's Mathematics course |
| `faculty5@example.test` | Faculty Two, assigned to Student Two's Physics course |
| `admin1@example.test` | Administrator, can post or update any student's balance |

## 课堂演示 / Four live checks

1. **查看数据库里的密文。** Open a second terminal in `Part2C` and run `.\.venv\Scripts\python.exe website/inspect_finance.py`. Student 3's balance appears as a 36-byte SQLite BLOB displayed in hexadecimal. The sample bytes vary with each setup and write. This inspection command reads SQLite without opening the key.
2. **用本人账号读取原值。** Sign in as `student3@example.test` and click **My tuition**. The statement shows **USD 1278.45**. Open `/api/tuition/3` on the same local server to see the single JSON field `balance_usd`. The role and student ID are checked on the server before decryption.
3. **用其他账号验证拒绝访问。** Log out. Sign in as `student4@example.test` and open `/tuition/3`. The server returns **403**. Repeat with `faculty2@example.test` on `/api/tuition/3`. This teacher can see Mathematics on the faculty dashboard and receives **403** for the tuition statement. A signed-out visit returns **401**.
4. **检查地址、错误和日志。** Sign in as `admin1@example.test`, find Student One on the admin dashboard, click **Tuition** and save a synthetic amount. The form sends the balance in a POST body and returns to `/tuition/3`. Run `.\.venv\Scripts\python.exe website/inspect_finance.py --audit` in the second terminal. Show the update and denial events. They record the actor, action and outcome. The denial uses a route template. For a reproducible error example, run the tests below and open `evidence/demonstration.txt`, which records a rejected input and the actual logged rows. Restore the original demo balance through the admin form to repeat the presentation.

## Implementation and data handling

| Sensitive field | Storage and authorized use |
|---|---|
| Outstanding tuition balance | Store an exact number of cents in eight bytes, then encrypt with AES-256-GCM. Each write uses a fresh 12-byte random nonce. The stored BLOB consists of the nonce, eight encrypted bytes and a 16-byte tag. Associated data binds the field, version and student ID. A changed record or a record moved between students fails authentication. |
| Course grade | The existing numeric column supports authorized averages, rankings and exports. Students read their own academic records. Faculty read and update assigned student/course/year/semester combinations. Administrators can manage school-wide records. Grades retain the baseline's SQLite storage format. |

The raw 32-byte key lives in a file outside the project. The default path is `%LOCALAPPDATA%\CS370-SIS\finance-v1.key` on Windows or `~/.config/CS370-SIS/finance-v1.key` on macOS/Linux. To use another location, set `SIS_FINANCE_KEY_FILE` to an absolute path outside the project in a private directory separate from the database. Set it consistently for setup and startup. Restrict the directory to the operator and back up the key separately. Losing the original key makes its balances unreadable. Creating a second key does not rotate existing records.

The setup command exclusively creates the key and refuses to replace one that already exists. A missing or invalid key, or a failed authentication tag on a stored balance, gives an authorized reader a generic **503**. Attempts to update an unreadable existing balance also fail. An existing Part 1 database receives the new table at startup, with no assumed balances for existing students. Administrators can post those students' first balances. `SIS_DATABASE` optionally selects a database path. Historical audit rows from before this change retain their original contents.

Tuition replies contain only `balance_usd`. The risk API returns `risk_level`. The academic records API returns the course rows, and school-wide trends contain aggregate results. Financial fields are excluded from academic dashboards and exports. Academic filters submit values via CSRF-protected POST. Record URLs use internal numeric IDs. Forms send private values in request bodies. Private responses use `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. The supplied local server's access log omits request targets. A separate deployment proxy would need its own log configuration.

## Tests and observed results

Run the Part C suite in a fresh terminal from `Part2C`. It creates temporary SQLite databases, random passwords and keys. It exercises login and CSRF through Flask's test client.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s website -p test_part2c.py -v
```

The recorded run used Windows, Python 3.15.2, SQLite 3.53.4, Flask 2.3.3 and cryptography 50.0.2. All **11 Part C tests** passed. **11 selected baseline regression checks** also passed, including login, assigned academic reads/writes, admin exports, audit logging, migration and logout. Test clients rendered the actual HTML templates and called the actual routes. The development access-log formatter was exercised separately in process.

| Evidence file | Contents |
|---|---|
| `evidence/part-c-tests.txt` | Names and results of the 11 Part C tests |
| `evidence/baseline-checks.txt` | Results for the 11 selected upstream checks |
| `evidence/demonstration.txt` | Measured SQLite bytes, rendered balance, API responses, invalid input, redirect and audit rows |

## Team integration

The included `website/` is a runnable copy of the team's integrated Part 1 application with the Part 2 C changes. Its direct baseline is `part B/website` at commit `9fc4a2bf7ef103cf511bc5e5aecb21edb2fb8b02`. This baseline includes the team's Argon2id login, role/assignment checks, CSRF protection and audit logger. The new dependency is `cryptography`. [Team source snapshot](https://github.com/sternstunde2005/CS370-Exam1-School-Mangement-/tree/9fc4a2bf7ef103cf511bc5e5aecb21edb2fb8b02/part%20B/website)

To merge only the new code into the same baseline, place `part2c.patch` in the team repo root, switch to your integration branch and run the following from that root.

```bash
git apply --check part2c.patch
git apply part2c.patch
python -m pip install -r "part B/website/requirements.txt"
python -m unittest discover -s "part B/website" -p test_part2c.py -v
```

If another Part 2 branch has changed the same files, merge the overlapping changes in `app.py` and the security hooks with the team, then run the suite on the merged application. Use the PDF for the Part C section of the team's report. The standalone package contains synthetic setup instructions and excludes runtime databases, demo passwords, keys and session material.

The original SIS is `zaydkassimi/school-management` at `cb6035cebfd40da5a244e2671d3a9631018e25a2`. The team's repository notes that the upstream snapshot has no declared license. This contribution preserves that attribution. [Upstream snapshot](https://github.com/zaydkassimi/school-management/tree/cb6035cebfd40da5a244e2671d3a9631018e25a2)
