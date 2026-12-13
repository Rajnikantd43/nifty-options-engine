from research.three_session_review import path_stats, corr


def test_first_touch_is_not_terminal_return():
    bars=[{'high':101,'low':89,'close':95},{'high':120,'low':94,'close':115}]
    result=path_stats(100,10,bars,1)
    assert result['first_touch']=='ADVERSE'
    assert result['signed_points']==15
    assert result['mae']==11


def test_double_touch_remains_ambiguous():
    assert path_stats(100,10,[{'high':111,'low':89,'close':101}],1)['first_touch']=='AMBIGUOUS'


def test_constant_feature_has_no_correlation():
    assert corr([(1,i) for i in range(10)]) is None
    assert corr([(i,2*i) for i in range(10)]) == 1
