from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file, make_response
import sqlite3
import secrets
from security_b import hash_password, authenticate, install_auth, init_auth_tables, revoke_session
from security_d import install_csrf, validate_academic_record
from security_mfa import (install_mfa, init_mfa_tables, requires_mfa, begin_challenge,
                          complete_challenge, pending_user, discard_challenge)
from flask import abort, g
from pathlib import Path
from security_c import (install_rbac, roles_required, connect_db,
                        require_assignment, read_records, deny, ROLES)
from functools import wraps
# import pandas as pd  # Removed due to Python 3.13 compatibility issues
import io
import csv
from datetime import datetime
import json
from fpdf import FPDF  # Using fpdf2 instead of pdfkit
from collections import defaultdict
import os
from audit_logger import log_event

app = Flask(__name__)
configured_signing_key = os.environ.get('SECRET_KEY')
if configured_signing_key is not None and len(configured_signing_key) < 32:
    raise RuntimeError('SECRET_KEY must be at least 32 characters.')
app.secret_key = configured_signing_key or secrets.token_urlsafe(32)
app.config['DATABASE'] = str(Path(__file__).resolve().parent / 'school.db')
install_auth(app)
install_rbac(app, log_event)
install_csrf(app)
install_mfa(app)  # Part 2-A: faculty TOTP configuration

# Database initialization
def init_db():
    print("Initializing database...")
    
    # Only create database if it doesn't exist
    database_exists = os.path.exists(app.config['DATABASE'])
    
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Create users table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL
        )
    ''')
    print("Created users table")
    
    # Create grades table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS grades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            module_name TEXT NOT NULL,
            grade REAL NOT NULL,
            teacher_name TEXT,
            academic_year TEXT DEFAULT '2024-2025',
            semester TEXT DEFAULT '1',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (student_id) REFERENCES users (id)
        )
    ''')
    print("Created grades table")
    
    # Create absences table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS absences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            module_name TEXT DEFAULT NULL,
            count INTEGER DEFAULT 0,
            total_hours INTEGER DEFAULT 0,
            academic_year TEXT DEFAULT '2024-2025',
            semester TEXT DEFAULT '1',
            FOREIGN KEY (student_id) REFERENCES users (id)
        )
    ''')
    print("Created absences table")
    
    # Create classes table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            academic_year TEXT DEFAULT '2024-2025',
            teacher_name TEXT
        )
    ''')
    print("Created classes table")
    
    # Create student_class table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS student_class (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            class_id INTEGER NOT NULL,
            FOREIGN KEY (student_id) REFERENCES users (id),
            FOREIGN KEY (class_id) REFERENCES classes (id)
        )
    ''')
    print("Created student_class table")
    
    # Create risk_thresholds table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS risk_thresholds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            min_grade REAL DEFAULT 10.0,
            max_absences INTEGER DEFAULT 10,
            risk_level TEXT DEFAULT 'medium'
        )
    ''')
    print("Created risk_thresholds table")
    
    # Insert default risk threshold
    cursor.execute('SELECT COUNT(*) FROM risk_thresholds')
    if cursor.fetchone()[0] == 0:
        cursor.execute('INSERT INTO risk_thresholds (min_grade, max_absences, risk_level) VALUES (10.0, 10, "medium")')
        print("Inserted default risk threshold")
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS faculty_assignments (
            faculty_id INTEGER NOT NULL REFERENCES users(id),
            student_id INTEGER NOT NULL REFERENCES users(id),
            module_name TEXT NOT NULL,
            academic_year TEXT NOT NULL,
            semester TEXT NOT NULL,
            PRIMARY KEY (faculty_id, student_id, module_name, academic_year, semester)
        )
    """)
    init_auth_tables(conn)
    init_mfa_tables(conn)
    print("Database initialization completed successfully")
    conn.commit()
    conn.close()
    
    if not database_exists:
        print("New database created. You can now add students and data.")
    else:
        print("Existing database loaded. Your data is preserved.")

# Part C: role authority comes from the database on every request.
login_required = roles_required('student', 'faculty', 'admin')
admin_required = roles_required('admin')

# Get risk level for a student
def get_student_risk_level(student_id):
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get student's average grade
    cursor.execute('''
        SELECT AVG(grade) FROM grades WHERE student_id = ?
    ''', (student_id,))
    avg_grade = cursor.fetchone()[0] or 0
    
    # Get student's total absences across all modules
    cursor.execute('SELECT SUM(count) FROM absences WHERE student_id = ?', (student_id,))
    total_absences_result = cursor.fetchone()
    total_absences = total_absences_result[0] if total_absences_result and total_absences_result[0] else 0
    
    # Get risk thresholds
    cursor.execute('SELECT min_grade, max_absences FROM risk_thresholds LIMIT 1')
    threshold = cursor.fetchone()
    min_grade, max_absences = threshold if threshold else (10.0, 10)
    
    conn.close()
    
    # Calculate risk level
    if avg_grade < min_grade and total_absences > max_absences:
        return 'high'
    elif avg_grade < min_grade or total_absences > max_absences:
        return 'medium'
    else:
        return 'low'

# Get student ranking
def get_student_ranking(student_id):
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get all students with their average grades
    cursor.execute('''
        SELECT u.id, u.name, AVG(g.grade) as avg_grade
        FROM users u
        LEFT JOIN grades g ON u.id = g.student_id
        WHERE u.role = 'student'
        GROUP BY u.id, u.name
        ORDER BY avg_grade DESC
    ''')
    
    students = cursor.fetchall()
    conn.close()
    
    # Find student's position
    for i, (sid, name, avg_grade) in enumerate(students, 1):
        if sid == student_id:
            return i, len(students), avg_grade or 0
    
    return None, len(students), 0

# Get student performance evolution over semesters
def get_student_evolution(student_id):
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get student's grades across semesters
    cursor.execute('''
        SELECT academic_year, semester, AVG(grade) as avg_grade,
               COUNT(CASE WHEN grade >= 10 THEN 1 END) as passed,
               COUNT(*) as total
        FROM grades
        WHERE student_id = ?
        GROUP BY academic_year, semester
        ORDER BY academic_year, semester
    ''', (student_id,))
    
    evolution_data = cursor.fetchall()
    conn.close()
    
    # Process data for visualization
    result = []
    for year, semester, avg_grade, passed, total in evolution_data:
        success_rate = (passed / total * 100) if total > 0 else 0
        result.append({
            'period': f"{year} S{semester}",
            'avg_grade': round(avg_grade, 2) if avg_grade else 0,
            'success_rate': round(success_rate, 1)
        })
    
    return result

# Routes
DASHBOARDS = {'student': 'student_dashboard', 'faculty': 'faculty_dashboard', 'admin': 'admin_dashboard'}


@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        if not email or len(email) > 254 or not password or len(password) > 1024:
            log_event(user_id=None, action='LOGIN', success=False, details='Invalid login input')
            flash('Invalid username or password')
            return render_template('login.html'), 401
        user, locked = authenticate(email, password)
        if user and requires_mfa(user[3]):
            return start_second_factor(user)
        if user:
            log_event(
                user_id=user[0],
                action='LOGIN',
                success=True,
                details=f'{user[3]} login successful'
            )
            return redirect(url_for(DASHBOARDS[user[3]]))
        else:
            log_event(
                user_id=email,
                action='LOGIN',
                success=False,
                details='Invalid login credentials'
            )
            flash('Too many failed attempts. Try again in 15 minutes.' if locked else 'Invalid username or password')
            return render_template('login.html'), 429 if locked else 401
    
    return render_template('login.html')

def start_second_factor(user):
    """Part 2-A: the password was correct; require a TOTP code before any session exists."""
    status = begin_challenge(user)
    if status == 'started':
        log_event(user[0], 'MFA_CHALLENGE', True, 'First factor verified; TOTP code required')
        return redirect(url_for('mfa_verify'))
    if status == 'locked':
        log_event(user[0], 'MFA_LOCKED', False, 'Sign-in blocked: too many invalid authentication codes')
        flash('Too many invalid authentication codes. Try again in 15 minutes.', 'error')
        return render_template('login.html'), 429
    log_event(user[0], 'MFA_NOT_ENROLLED', False, 'Faculty sign-in blocked: MFA not enrolled')
    flash('Multi-factor authentication is required for faculty accounts, but this account '
          'is not enrolled yet. Contact the administrator to enroll an authenticator app.', 'error')
    return render_template('login.html'), 403


@app.route('/login/mfa', methods=['GET', 'POST'])
def mfa_verify():
    if request.method == 'POST':
        status, user = complete_challenge(request.form.get('code', ''))
        if status == 'verified':
            log_event(user[0], 'LOGIN', True, f'{user[3]} login successful (first factor + TOTP)')
            return redirect(url_for(DASHBOARDS[user[3]]))
        if status == 'invalid':
            log_event(user[0], 'MFA_VERIFY', False, 'Invalid or expired authentication code')
            flash('Invalid or expired authentication code.', 'error')
            return render_template('mfa_verify.html'), 401
        if status == 'locked':
            log_event(user[0], 'MFA_LOCKED', False, 'Too many invalid authentication codes')
            flash('Too many invalid authentication codes. Try again in 15 minutes.', 'error')
            return render_template('login.html'), 429
        # 'missing': expired, cancelled, already used or forged challenge.
        log_event(user[0] if user else None, 'MFA_VERIFY', False,
                  'No valid MFA challenge (expired, cancelled, used or forged)')
        flash('Your sign-in attempt expired. Sign in with your password again.', 'error')
        return redirect(url_for('login'))
    if pending_user() is None:
        flash('Sign in with your password first.', 'error')
        return redirect(url_for('login'))
    return render_template('mfa_verify.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        name = request.form['name']
        email = request.form['email']
        password = request.form['password']
        if not 12 <= len(password) <= 1024:
            flash('Use a password between 12 and 1024 characters.')
            return render_template('register.html'), 400
        
        conn = sqlite3.connect(app.config['DATABASE'])
        cursor = conn.cursor()
        
        # Check if email already exists
        cursor.execute('SELECT id FROM users WHERE email = ?', (email,))
        if cursor.fetchone():
            flash('Email already registered')
            conn.close()
            return render_template('register.html')
        
        # Insert new user
        hashed_password = hash_password(password)
        cursor.execute('INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)', 
                      (name, email, hashed_password, 'student'))
        
        # Create default absence record for new student
        student_id = cursor.lastrowid
        
        conn.commit()
        conn.close()
        
        log_event(
            user_id=student_id,
            action='STUDENT_REGISTERED',
            success=True,
            details='New student account registered'
        )
        
        flash('Registration successful! Please login.')
        return redirect(url_for('login'))
    
    return render_template('register.html')

@app.route('/admin_dashboard', methods=['GET', 'POST'])
@admin_required
def admin_dashboard():
    if request.method == 'POST':
        save_academic_record()
        flash('Student data updated successfully!')
        return redirect(url_for('admin_dashboard'))

    # Get filter parameters
    academic_year = request.args.get('academic_year', '2024-2025')
    module_filter = request.args.get('module', '')
    teacher_filter = request.args.get('teacher', '')
    risk_filter = request.args.get('risk', '')
    semester_filter = request.args.get('semester', '')
    
    # Get all students with their grades and absences
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Build query with filters
    query = '''
        SELECT u.id, u.name, u.email, 
               g.module_name,
               g.grade,
               COALESCE(a.count, 0) as absences,
               g.teacher_name,
               g.academic_year,
               g.semester
        FROM users u
        LEFT JOIN grades g ON u.id = g.student_id
        LEFT JOIN absences a ON (u.id = a.student_id AND g.module_name = a.module_name 
                                AND g.academic_year = a.academic_year AND g.semester = a.semester)
        WHERE u.role = 'student'
    '''
    
    params = []
    if academic_year:
        query += ' AND (g.academic_year = ? OR g.academic_year IS NULL)'
        params.append(academic_year)
    if module_filter:
        query += ' AND g.module_name LIKE ?'
        params.append(f'%{module_filter}%')
    if teacher_filter:
        query += ' AND g.teacher_name LIKE ?'
        params.append(f'%{teacher_filter}%')
    if semester_filter:
        query += ' AND g.semester = ?'
        params.append(semester_filter)
    
    query += ' ORDER BY u.name'
    
    try:
        cursor.execute(query, params)
        students_data = cursor.fetchall()
        
        # Get unique values for filters
        cursor.execute('SELECT DISTINCT academic_year FROM grades WHERE academic_year IS NOT NULL')
        academic_years = [row[0] for row in cursor.fetchall()]
        
        cursor.execute('SELECT DISTINCT module_name FROM grades WHERE module_name IS NOT NULL')
        modules = [row[0] for row in cursor.fetchall()]
        
        cursor.execute('SELECT DISTINCT teacher_name FROM grades WHERE teacher_name IS NOT NULL')
        teachers = [row[0] for row in cursor.fetchall()]
        
        cursor.execute('SELECT DISTINCT semester FROM grades WHERE semester IS NOT NULL')
        semesters = [row[0] for row in cursor.fetchall()]
        
        # Process data to group by student
        students = {}
        for row in students_data:
            if len(row) < 9:  # Skip incomplete rows
                continue
                
            student_id, name, email, module_name, grade, absences, teacher_name, year, semester = row
            
            if student_id not in students:
                students[student_id] = {
                    'id': student_id,
                    'name': name,
                    'email': email,
                    'absences': absences,
                    'modules': [],
                    'risk_level': get_student_risk_level(student_id),
                    'avg_grade': 0,
                    'total_modules': 0
                }
            
            if module_name:  # Only add if module name exists
                students[student_id]['modules'].append({
                    'name': module_name,
                    'grade': grade,
                    'status': 'Admis' if grade >= 10 else 'Non Admis',
                    'teacher': teacher_name,
                    'year': year,
                    'semester': semester,
                    'absences': absences
                })
                students[student_id]['total_modules'] += 1
                students[student_id]['avg_grade'] += grade
        
        # Calculate average grades
        for student in students.values():
            if student['total_modules'] > 0:
                student['avg_grade'] = student['avg_grade'] / student['total_modules']
        
        # Apply risk filter
        if risk_filter:
            students = {k: v for k, v in students.items() if v['risk_level'] == risk_filter}
    except Exception as e:
        flash(f'Error: {str(e)}')
        students = {}
        academic_years = []
        modules = []
        teachers = []
        semesters = []
    
    conn.close()
    
    return render_template('admin_dashboard.html', 
                         students=students.values(),
                         academic_years=academic_years,
                         modules=modules,
                         teachers=teachers,
                         semesters=semesters,
                         current_filters={
                             'academic_year': academic_year,
                             'module': module_filter,
                             'teacher': teacher_filter,
                             'risk': risk_filter,
                             'semester': semester_filter
                         })

@app.route('/student_dashboard')
@roles_required('student')
def student_dashboard():    
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get student's grades with absences for each module
    cursor.execute('''
        SELECT g.module_name, g.grade, g.teacher_name, g.academic_year, g.semester,
               COALESCE(a.count, 0) as absences
        FROM grades g
        LEFT JOIN absences a ON (g.student_id = a.student_id AND g.module_name = a.module_name 
                                AND g.academic_year = a.academic_year AND g.semester = a.semester)
        WHERE g.student_id = ? 
        ORDER BY g.academic_year, g.semester, g.module_name
    ''', (session['user_id'],))
    grades = cursor.fetchall()
    
    conn.close()
    
    # Process grades with status
    processed_grades = []
    total_absences = 0
    
    for module_name, grade, teacher_name, academic_year, semester, module_absences in grades:
        processed_grades.append({
            'module': module_name,
            'grade': grade,
            'status': 'Admis' if grade >= 10 else 'Non Admis',
            'teacher': teacher_name,
            'year': academic_year,
            'semester': semester,
            'absences': module_absences
        })
        total_absences += module_absences
    
    # Get risk level and ranking
    risk_level = get_student_risk_level(session['user_id'])
    ranking, total_students, avg_grade = get_student_ranking(session['user_id'])
    
    # Get performance evolution
    evolution_data = get_student_evolution(session['user_id'])
    
    return render_template('student_dashboard.html', 
                         grades=processed_grades, 
                         total_absences=total_absences,
                         name=session['name'],
                         risk_level=risk_level,
                         ranking=ranking,
                         total_students=total_students,
                         avg_grade=avg_grade,
                         evolution_data=evolution_data)

@app.route('/analytics')
@admin_required
def analytics():
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get overall statistics
    cursor.execute('SELECT COUNT(*) FROM users WHERE role = "student"')
    total_students = cursor.fetchone()[0]
    
    cursor.execute('SELECT AVG(grade) FROM grades')
    overall_avg = cursor.fetchone()[0] or 0
    
    cursor.execute('SELECT COUNT(*) FROM grades WHERE grade < 10')
    failed_modules = cursor.fetchone()[0]
    
    cursor.execute('SELECT COUNT(*) FROM grades')
    total_modules = cursor.fetchone()[0]
    
    # Get students at risk (with only unique student names and total absences across all modules)
    cursor.execute('''
        SELECT u.name, AVG(g.grade) as avg_grade,
        (SELECT SUM(count) FROM absences WHERE student_id = u.id) as absences
        FROM users u
        LEFT JOIN grades g ON u.id = g.student_id
        WHERE u.role = 'student'
        GROUP BY u.id, u.name
        HAVING avg_grade < 10 OR absences > 10
    ''')
    at_risk_students = cursor.fetchall()
    
    # Get module performance
    cursor.execute('''
        SELECT module_name, AVG(grade) as avg_grade, COUNT(*) as student_count
        FROM grades
        GROUP BY module_name
        ORDER BY avg_grade DESC
    ''')
    module_performance = cursor.fetchall()
    
    # Get performance evolution by semester
    cursor.execute('''
        SELECT academic_year, semester, 
               AVG(grade) as avg_grade,
               COUNT(CASE WHEN grade >= 10 THEN 1 END) as passed,
               COUNT(*) as total
        FROM grades
        GROUP BY academic_year, semester
        ORDER BY academic_year, semester
    ''')
    
    performance_evolution = []
    for year, semester, avg_grade, passed, total in cursor.fetchall():
        success_rate = (passed / total * 100) if total > 0 else 0
        performance_evolution.append({
            'period': f"{year} S{semester}",
            'avg_grade': round(avg_grade, 2) if avg_grade else 0,
            'success_rate': round(success_rate, 1)
        })
    
    conn.close()
    
    return render_template('analytics.html',
                         total_students=total_students,
                         overall_avg=overall_avg,
                         failed_modules=failed_modules,
                         total_modules=total_modules,
                         at_risk_students=at_risk_students,
                         module_performance=module_performance,
                         performance_evolution=performance_evolution)

@app.route('/export_data')
@admin_required
def export_data():
    format_type = request.args.get('format', 'csv')
    
    conn = sqlite3.connect(app.config['DATABASE'])
    
    if format_type == 'excel':
        # Create Excel file with simplified pandas approach
        query = '''
            SELECT u.name, u.email, g.module_name, g.grade, g.teacher_name, 
                   g.academic_year, g.semester, 
                   COALESCE(a.count, 0) as absences
            FROM users u
            LEFT JOIN grades g ON u.id = g.student_id
            LEFT JOIN absences a ON (u.id = a.student_id AND g.module_name = a.module_name 
                                    AND g.academic_year = a.academic_year AND g.semester = a.semester)
            WHERE u.role = 'student'
            ORDER BY u.name, g.academic_year, g.semester, g.module_name
        '''
        
        try:
            # Get data using cursor instead of pandas
            cursor = conn.cursor()
            cursor.execute(query)
            data = cursor.fetchall()
            
            # Process data manually
            processed_data = []
            for row in data:
                grade = row[3]
                status = 'Admis' if grade and grade >= 10 else 'Non Admis' if grade is not None else 'N/A'
                processed_row = [
                    row[0],  # Student Name
                    row[1],  # Email
                    row[2] or 'N/A',  # Module
                    f"{grade:.2f}" if grade is not None else 'N/A',  # Grade
                    row[4] or 'N/A',  # Teacher
                    row[5] or 'N/A',  # Academic Year
                    row[6] or 'N/A',  # Semester
                    str(row[7]),  # Absences
                    status  # Status
                ]
                processed_data.append(processed_row)
            
            # Calculate summary data
            students = set([row[0] for row in data])
            total_students = len(students)
            grades = [row[3] for row in data if row[3] is not None]
            avg_grade = sum(grades) / len(grades) if grades else 0
            passed = len([g for g in grades if g >= 10])
            failed = len(grades) - passed
            success_rate = (passed / len(grades) * 100) if grades else 0
            
            # Create Excel file using openpyxl directly
            from openpyxl import Workbook
            wb = Workbook()
            
            # Student Data sheet
            ws1 = wb.active
            ws1.title = "Student Data"
            headers = ['Student Name', 'Email', 'Module', 'Grade', 'Teacher', 
                      'Academic Year', 'Semester', 'Absences', 'Status']
            ws1.append(headers)
            
            for row in processed_data:
                ws1.append(row)
            
            # Summary sheet
            ws2 = wb.create_sheet("Summary")
            summary_headers = ['Metric', 'Value']
            ws2.append(summary_headers)
            ws2.append(['Total Students', total_students])
            ws2.append(['Overall Average', f"{avg_grade:.2f}/20"])
            ws2.append(['Success Rate', f"{success_rate:.1f}%"])
            ws2.append(['Failed Modules', failed])
            
            # Save to memory
            output = io.BytesIO()
            wb.save(output)
            output.seek(0)
            conn.close()
            
            # Send as Excel file
            return send_file(
                output,
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                as_attachment=True,
                download_name=f'student_data_{datetime.now().strftime("%Y%m%d")}.xlsx'
            )
            
        except Exception as e:
            conn.close()
            return f"Error generating export file: {str(e)}", 500
    
    elif format_type == 'pdf':
        try:
            # Create PDF report using FPDF (no external dependencies)
            cursor = conn.cursor()
            
            # Get student data with proper join between grades and absences
            cursor.execute('''
                SELECT u.name, u.email, g.module_name, g.grade, g.teacher_name, 
                       g.academic_year, g.semester, 
                       COALESCE(a.count, 0) as absences
                FROM users u
                LEFT JOIN grades g ON u.id = g.student_id
                LEFT JOIN absences a ON (u.id = a.student_id AND g.module_name = a.module_name 
                                        AND g.academic_year = a.academic_year AND g.semester = a.semester)
                WHERE u.role = 'student'
                ORDER BY u.name, g.academic_year, g.semester, g.module_name
            ''')
            student_data = cursor.fetchall()
            
            # Get overall statistics
            cursor.execute('SELECT COUNT(*) FROM users WHERE role = "student"')
            total_students = cursor.fetchone()[0]
            
            cursor.execute('SELECT AVG(grade) FROM grades')
            overall_avg = cursor.fetchone()[0] or 0
            
            cursor.execute('SELECT COUNT(*) FROM grades WHERE grade < 10')
            failed_modules = cursor.fetchone()[0]
            
            cursor.execute('SELECT COUNT(*) FROM grades')
            total_modules = cursor.fetchone()[0]
            
            success_rate = ((total_modules - failed_modules) / total_modules * 100) if total_modules > 0 else 0
            
            # Get at-risk students for the report
            cursor.execute('''
                SELECT u.name, AVG(g.grade) as avg_grade,
                (SELECT SUM(count) FROM absences WHERE student_id = u.id) as absences
                FROM users u
                LEFT JOIN grades g ON u.id = g.student_id
                WHERE u.role = 'student'
                GROUP BY u.id, u.name
                HAVING avg_grade < 10 OR absences > 10
            ''')
            at_risk_students = cursor.fetchall()
            
            # Get module performance
            cursor.execute('''
                SELECT module_name, AVG(grade) as avg_grade, COUNT(*) as student_count
                FROM grades
                GROUP BY module_name
                ORDER BY avg_grade DESC
            ''')
            module_performance = cursor.fetchall()
            
            conn.close()
            
            # Create PDF using FPDF
            class PDF(FPDF):
                def header(self):
                    # Logo - if you have one
                    # self.image('logo.png', 10, 8, 33)
                    self.set_font('Arial', 'B', 15)
                    self.cell(0, 10, 'School Management System - Performance Report', 0, 1, 'C')
                    self.set_font('Arial', 'I', 10)
                    self.cell(0, 10, f'Generated on {datetime.now().strftime("%d/%m/%Y")}', 0, 1, 'C')
                    self.ln(5)
                
                def footer(self):
                    self.set_y(-15)
                    self.set_font('Arial', 'I', 8)
                    self.cell(0, 10, f'Page {self.page_no()}', 0, 0, 'C')
                
                def section_title(self, title):
                    self.set_font('Arial', 'B', 12)
                    self.set_fill_color(100, 149, 237)  # Cornflower blue
                    self.cell(0, 10, title, 0, 1, 'L', True)
                    self.ln(5)
                
                def table_header(self, headers):
                    self.set_font('Arial', 'B', 10)
                    self.set_fill_color(200, 220, 255)
                    
                    # Calculate column widths based on content
                    col_widths = []
                    total_width = self.w - 20  # Page width minus margins
                    
                    # Simple algorithm - divide equally for now
                    col_width = total_width / len(headers)
                    
                    for header in headers:
                        self.cell(col_width, 7, header, 1, 0, 'C', True)
                    self.ln()
                
                def table_row(self, data, col_widths=None):
                    self.set_font('Arial', '', 9)
                    
                    if not col_widths:
                        # Use equal width for columns
                        col_width = (self.w - 20) / len(data)
                        col_widths = [col_width] * len(data)
                    
                    for i, item in enumerate(data):
                        # Convert any non-string data
                        if item is None:
                            item = 'N/A'
                        elif not isinstance(item, str):
                            item = str(item)
                        
                        # Make sure cell doesn't overflow to next page
                        if self.get_y() + 7 > self.page_break_trigger:
                            self.add_page()
                        
                        self.cell(col_widths[i], 7, item, 1, 0, 'L')
                    self.ln()
            
            # Initialize PDF
            pdf = PDF()
            pdf.set_auto_page_break(True, margin=15)
            pdf.add_page()
            
            # Summary section
            pdf.section_title('Performance Summary')
            pdf.set_font('Arial', '', 10)
            pdf.cell(40, 10, f'Total Students: {total_students}', 0, 0)
            pdf.cell(60, 10, f'Overall Average: {overall_avg:.2f}/20', 0, 0)
            pdf.cell(50, 10, f'Success Rate: {success_rate:.1f}%', 0, 0)
            pdf.cell(40, 10, f'Failed Modules: {failed_modules}/{total_modules}', 0, 1)
            pdf.ln(5)
            
            # Students at Risk section
            if at_risk_students:
                pdf.add_page()
                pdf.section_title('Students at Risk')
                
                # Table header
                headers = ['Student Name', 'Average Grade', 'Absences', 'Risk Level', 'Recommendations']
                pdf.table_header(headers)
                
                # Table data
                for name, avg_grade, absences in at_risk_students:
                    risk_level = 'High' if (avg_grade or 0) < 10 and absences > 10 else 'Medium'
                    recommendation = "Weekly tutoring + checks" if risk_level == "High" else "Study groups + practice"
                    pdf.table_row([name, f"{avg_grade:.2f}/20", str(absences), risk_level, recommendation])
                pdf.ln(10)
            
            # Module Performance section
            if module_performance:
                pdf.add_page()
                pdf.section_title('Module Performance')
                
                # Table header
                headers = ['Module', 'Average Grade', 'Students', 'Success Rate']
                pdf.table_header(headers)
                
                # Table data
                for module_name, avg_grade, student_count in module_performance:
                    module_success = (avg_grade / 20 * 100) if avg_grade else 0
                    pdf.table_row([
                        module_name, 
                        f"{avg_grade:.2f}/20", 
                        str(student_count), 
                        f"{module_success:.1f}%"
                    ])
                pdf.ln(10)
            
            # Student Performance Data section
            pdf.add_page()
            pdf.section_title('Student Performance Data')
            
            # Limit columns to fit on page - show most important ones
            headers = ['Name', 'Email', 'Module', 'Grade', 'Teacher', 'Absences']
            pdf.table_header(headers)
            
            # Table data (limited to key columns)
            for student in student_data:
                pdf.table_row([
                    student[0],    # name
                    student[1],    # email
                    student[2] or 'N/A',   # module
                    f"{student[3]:.2f}" if student[3] else 'N/A',  # grade
                    student[4] or 'N/A',   # teacher
                    str(student[7] or '0')  # absences
                ])
            
            # Get PDF as bytes
            pdf_payload = pdf.output()
            pdf_bytes = pdf_payload.encode('latin1') if isinstance(pdf_payload, str) else bytes(pdf_payload)
            
            # Return PDF file
            return send_file(
                io.BytesIO(pdf_bytes),
                mimetype='application/pdf',
                as_attachment=True,
                download_name=f'student_report_{datetime.now().strftime("%Y%m%d")}.pdf'
            )
            
        except Exception as e:
            return f"Error generating report: {str(e)}", 500
    
    else:  # CSV
        cursor = conn.cursor()
        cursor.execute('''
            SELECT u.name, u.email, g.module_name, g.grade, g.teacher_name, 
                   g.academic_year, g.semester, 
                   COALESCE(a.count, 0) as absences
            FROM users u
            LEFT JOIN grades g ON u.id = g.student_id
            LEFT JOIN absences a ON (u.id = a.student_id AND g.module_name = a.module_name 
                                    AND g.academic_year = a.academic_year AND g.semester = a.semester)
            WHERE u.role = 'student'
            ORDER BY u.name, g.academic_year, g.semester, g.module_name
        ''')
        
        data = cursor.fetchall()
        conn.close()
        
        # Create CSV in memory with improved formatting
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Name', 'Email', 'Module', 'Grade', 'Teacher', 'Academic Year', 'Semester', 'Absences', 'Status'])
        
        # Add status column and format grades
        formatted_data = []
        for row in data:
            # Calculate status
            grade = row[3]
            status = 'Admis' if grade and grade >= 10 else 'Non Admis' if grade is not None else 'N/A'
            
            # Format grade to 2 decimal places if not None
            formatted_grade = f"{grade:.2f}" if grade is not None else 'N/A'
            
            # Create new row with formatted data
            new_row = [
                row[0],                    # Name
                row[1],                    # Email
                row[2] or 'N/A',           # Module
                formatted_grade,           # Grade
                row[4] or 'N/A',           # Teacher
                row[5] or 'N/A',           # Academic Year
                row[6] or 'N/A',           # Semester
                str(row[7]),               # Absences
                status                     # Status
            ]
            formatted_data.append(new_row)
        
        # Write the formatted data
        writer.writerows(formatted_data)
        
        # Add summary data
        writer.writerow([])
        writer.writerow(['SUMMARY'])
        
        # Calculate summary metrics
        students = set([row[0] for row in data])
        total_students = len(students)
        grades = [row[3] for row in data if row[3] is not None]
        avg_grade = sum(grades) / len(grades) if grades else 0
        passed = len([g for g in grades if g >= 10])
        failed = len(grades) - passed
        success_rate = (passed / len(grades) * 100) if grades else 0
        
        # Write summary rows
        writer.writerow(['Total Students', total_students])
        writer.writerow(['Overall Average', f"{avg_grade:.2f}/20"])
        writer.writerow(['Success Rate', f"{success_rate:.1f}%"])
        writer.writerow(['Failed Modules', failed])
        
        output.seek(0)
        
        return send_file(
            io.BytesIO(output.getvalue().encode('utf-8')),
            mimetype='text/csv',
            as_attachment=True,
            download_name=f'student_data_{datetime.now().strftime("%Y%m%d")}.csv'
        )

@app.route('/api/student_risk/<int:student_id>')
@roles_required('student', 'admin')
def api_student_risk(student_id):
    if g.user['role'] == 'student' and student_id != g.user['id']:
        deny(403, 'Students may only read their own risk assessment.')
    with connect_db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id = ? AND role = 'student'", (student_id,)).fetchone():
            abort(404)
    risk_level = get_student_risk_level(student_id)
    ranking, total_students, avg_grade = get_student_ranking(student_id)
    evolution_data = get_student_evolution(student_id)
    
    return jsonify({
        'risk_level': risk_level,
        'ranking': ranking,
        'total_students': total_students,
        'avg_grade': avg_grade,
        'evolution_data': evolution_data
    })

@app.route('/api/performance_evolution')
@admin_required
def api_performance_evolution():
    conn = sqlite3.connect(app.config['DATABASE'])
    cursor = conn.cursor()
    
    # Get performance evolution by semester
    cursor.execute('''
        SELECT academic_year, semester, 
               AVG(grade) as avg_grade,
               COUNT(CASE WHEN grade >= 10 THEN 1 END) as passed,
               COUNT(*) as total
        FROM grades
        GROUP BY academic_year, semester
        ORDER BY academic_year, semester
    ''')
    
    performance_data = cursor.fetchall()
    conn.close()
    
    result = []
    for year, semester, avg_grade, passed, total in performance_data:
        success_rate = (passed / total * 100) if total > 0 else 0
        result.append({
            'period': f"{year} S{semester}",
            'avg_grade': round(avg_grade, 2) if avg_grade else 0,
            'success_rate': round(success_rate, 1)
        })
    
    return jsonify(result)

@app.route('/logout', methods=['POST'])
def logout():
    user_id = session.get('user_id')
    discard_challenge()
    revoke_session()
    log_event(user_id=user_id, action='LOGOUT', success=True, details='Server session revoked')
    return redirect(url_for('login'))

def save_academic_record():
    try:
        student_id, module, grade, absences, teacher, year, semester = validate_academic_record(request.form)
    except ValueError as error:
        abort(400, description=str(error))
    with connect_db() as conn:
        # Lock before checking assignments so revocation cannot race this write.
        conn.execute('BEGIN IMMEDIATE')
        require_assignment(conn, student_id, module, year, semester)
        if not conn.execute("SELECT 1 FROM users WHERE id = ? AND role = 'student'", (student_id,)).fetchone():
            abort(400, description='Choose an existing student.')
        if g.user['role'] == 'faculty':
            teacher = g.user['name']
        key = (student_id, module, year, semester)
        exists = conn.execute('''SELECT 1 FROM grades WHERE student_id = ?
            AND module_name = ? AND academic_year = ? AND semester = ?''', key).fetchone()
        if exists:
            conn.execute('''UPDATE grades SET grade = ?, teacher_name = ? WHERE student_id = ?
                AND module_name = ? AND academic_year = ? AND semester = ?''', (grade, teacher, *key))
        else:
            conn.execute('''INSERT INTO grades (grade, teacher_name, student_id, module_name,
                academic_year, semester) VALUES (?, ?, ?, ?, ?, ?)''', (grade, teacher, *key))
        exists = conn.execute('''SELECT 1 FROM absences WHERE student_id = ?
            AND module_name = ? AND academic_year = ? AND semester = ?''', key).fetchone()
        if exists:
            conn.execute('''UPDATE absences SET count = ? WHERE student_id = ? AND module_name = ?
                AND academic_year = ? AND semester = ?''', (absences, *key))
        else:
            conn.execute('''INSERT INTO absences (count, student_id, module_name, academic_year,
                semester) VALUES (?, ?, ?, ?, ?)''', (absences, *key))
    log_event(g.user['id'], 'STUDENT_RECORD_UPDATED', True,
              f'Student {student_id}; {module}; {year}; S{semester}')


@app.route('/faculty_dashboard', methods=['GET', 'POST'])
@roles_required('faculty')
def faculty_dashboard():
    if request.method == 'POST':
        save_academic_record()
        flash('Assigned record updated successfully.')
        return redirect(url_for('faculty_dashboard'))
    with connect_db() as conn:
        assignments = conn.execute('''SELECT f.student_id, u.name, f.module_name,
            f.academic_year, f.semester FROM faculty_assignments f
            JOIN users u ON u.id = f.student_id AND u.role = 'student'
            WHERE f.faculty_id = ? ORDER BY u.name, f.module_name''', (g.user['id'],)).fetchall()
    records = {sid: read_records(sid) for sid in {row[0] for row in assignments}}
    return render_template('faculty_dashboard.html', assignments=assignments, records=records)


@app.route('/api/student_records/<int:student_id>')
@roles_required('student', 'faculty', 'admin')
def api_student_records(student_id):
    return jsonify(student_id=student_id, records=read_records(student_id))


if __name__ == '__main__':
    init_db()
    app.run(host='127.0.0.1', debug=False)

